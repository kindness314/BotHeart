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

    async def _check_private_owner(self, person_id: str, channel_key: str) -> None:
        platform, channel_type, external = channel_key.split(':', 2)
        if channel_type == 'private':
            binding = await self.db.query_one('SELECT person_id FROM bindings WHERE platform=? AND external_id=?',
                                              (platform, external))
            owner = binding['person_id'] if binding else f'{platform}:{external}'
            if owner != person_id:
                raise ValueError('私聊会话不属于当前人物')

    async def _sources(
        self,
        person_id: str,
        channel_key: str,
        ids: list[str],
        *,
        skip_private_check: bool = False,
    ) -> list[dict]:
        if not skip_private_check:
            await self._check_private_owner(person_id, channel_key)
        sources = await resolve_sources(self.db, person_id, channel_key, ids)
        if not sources or any(s['channel_key'] != channel_key for s in sources):
            raise ValueError('画像必须引用当前原始会话的有效来源')
        for source in sources:
            if source['actor'] == 'tool':
                raise ValueError('工具结果不能用作人物画像证据')

        msg_ids = list(dict.fromkeys(s['id'] for s in sources if s['source_id'].startswith('message:')))
        exp_ids = list(dict.fromkeys(s['id'] for s in sources if s['source_id'].startswith('experience:')))

        msg_rows: dict[str, dict] = {}
        if msg_ids:
            placeholders = ','.join('?' * len(msg_ids))
            rows = await self.db.query(
                f'SELECT id, role, content, plugin_derived, sender_id FROM messages WHERE id IN ({placeholders})',
                tuple(msg_ids),
            )
            msg_rows = {r['id']: r for r in rows}

        exp_msg_rows: dict[str, list[dict]] = {eid: [] for eid in exp_ids}
        exp_owners: dict[str, str] = {}
        if exp_ids:
            placeholders = ','.join('?' * len(exp_ids))
            for r in await self.db.query(
                f'SELECT s.experience_id, m.role, m.content, m.plugin_derived FROM experience_sources s '
                f'JOIN messages m ON m.id=s.message_id WHERE s.experience_id IN ({placeholders})',
                tuple(exp_ids),
            ):
                exp_msg_rows.setdefault(r['experience_id'], []).append(r)
            for r in await self.db.query(
                f'SELECT id, person_id FROM experiences WHERE id IN ({placeholders})',
                tuple(exp_ids),
            ):
                exp_owners[r['id']] = r['person_id']

        platform = channel_key.split(':', 1)[0]
        senders_to_check = list(dict.fromkeys(
            str((msg_rows.get(s['id']) or {}).get('sender_id') or '')
            for s in sources
            if s['source_id'].startswith('message:') and s['actor'] in {'user', 'human'}
        ))
        sender_bindings: dict[str, str] = {}
        if senders_to_check:
            placeholders = ','.join('?' * len(senders_to_check))
            for r in await self.db.query(
                f'SELECT external_id, person_id FROM bindings WHERE platform=? AND external_id IN ({placeholders})',
                (platform, *senders_to_check),
            ):
                sender_bindings[r['external_id']] = r['person_id']

        for source in sources:
            if source['source_id'].startswith('message:'):
                mrow = msg_rows.get(source['id'])
                if mrow is None:
                    raise ValueError('来源不存在、已撤回或不在本会话可见范围')
                messages = [mrow]
            else:
                messages = exp_msg_rows.get(source['id'], [])
            if any(is_plugin_source(message) for message in messages):
                raise ValueError('插件指令或结果不能用作人物画像证据')
            if source['source_id'].startswith('message:') and source['actor'] in {'user', 'human'}:
                mrow = msg_rows.get(source['id']) or {}
                sender = str(mrow.get('sender_id') or '')
                owner = sender_bindings.get(sender, f'{platform}:{sender}')
                if owner != person_id:
                    raise ValueError('不能把其他人的原话写成当前人物的认识来源')
            elif source['source_id'].startswith('experience:'):
                if exp_owners.get(source['id']) != person_id:
                    raise ValueError('经历不属于当前人物')
        return sources

    async def _validate(self, person_id: str, channel_key: str, profile: dict, *, omit_invalid_sources: bool = False) -> tuple[dict, list[str]]:
        self._scope(person_id, channel_key)
        if not isinstance(profile, dict) or set(profile) != set(LAYERS):
            raise ValueError('画像必须包含 facts、judgments、relationship_notes 三层')
        # 批量预校验一次私聊归属；单次 _validate 内对重复引用的 source_ids 做内存复用，消除逐项 N+1 SQL。
        private_owner_error: ValueError | None = None
        try:
            await self._check_private_owner(person_id, channel_key)
        except ValueError as exc:
            if not omit_invalid_sources:
                raise
            private_owner_error = exc

        # 收集所有待验证的合法字符串 source_id，一次性批量检查
        source_cache: dict[str, dict | ValueError] = {}
        if private_owner_error is None:
            candidate_ids: list[str] = []
            for layer in LAYERS:
                items = profile[layer]
                if isinstance(items, list):
                    for item in items:
                        if isinstance(item, dict) and isinstance(item.get('source_ids'), list):
                            for sid in item['source_ids']:
                                if isinstance(sid, str) and sid and sid not in source_cache:
                                    candidate_ids.append(sid)
            unique_candidates = list(dict.fromkeys(candidate_ids))
            if unique_candidates:
                try:
                    resolved = await self._sources(person_id, channel_key, unique_candidates, skip_private_check=True)
                    for src in resolved:
                        source_cache[src['source_id']] = src
                except ValueError:
                    # 存在部分非法来源时退回逐项检查并缓存结果，保证异常语义与单条忽略语义完全一致
                    pass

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
                    if private_owner_error is not None:
                        raise private_owner_error
                    raw_ids = item['source_ids']
                    if (
                        isinstance(raw_ids, list)
                        and raw_ids
                        and all(isinstance(sid, str) and sid in source_cache and isinstance(source_cache[sid], dict) for sid in raw_ids)
                    ):
                        dedup_ids = list(dict.fromkeys(raw_ids))
                        sources = [source_cache[sid] for sid in dedup_ids]  # type: ignore[misc]
                    else:
                        sources = await self._sources(person_id, channel_key, raw_ids, skip_private_check=True)
                        for src in sources:
                            source_cache[src['source_id']] = src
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
            created_at = time.time()
            await self.db.execute('INSERT INTO person_profile_versions(id,revision,person_id,channel_key,profile_json,source_ids_json,created_at) '
                                  'VALUES(?,?,?,?,?,?,?)', (id, revision, person_id, channel_key,
                                  json.dumps(cleaned, ensure_ascii=False), json.dumps(ids, ensure_ascii=False), created_at))
            return {
                'id': id,
                'person_id': person_id,
                'channel_key': channel_key,
                'revision': revision,
                'created_at': created_at,
                'profile': cleaned,
                'source_ids': ids,
            }

    async def context(self, person_id: str, channel_key: str) -> str:
        try:
            record = await self.current(person_id, channel_key)
        except ValueError:
            return ''  # 失效来源不得触发旧版本或legacy回退。
        if not record or not record['source_ids']:
            return ''
        profile = record.get('profile') or {}
        labels = (('facts', '事实'), ('judgments', '印象与判断'), ('relationship_notes', '相处笔记'))
        lines: list[str] = []
        for key, title in labels:
            entries = [
                ' '.join(str(item.get('content') or '').split())
                for item in (profile.get(key) or [])
                if isinstance(item, dict) and str(item.get('content') or '').strip()
            ]
            if entries:
                lines.append(f'【{title}】' + '；'.join(entries))
        if not lines:
            return ''
        return (
            f"——我对这个人的认识（v{record['revision']}，我自己写下可修订；判断不是事实，关系笔记不是人格指令）——\n"
            + '\n'.join(lines)
        )

    async def raw_records(self, person_id: str, channel_key: str) -> list[dict]:
        """最近原话/经历，压缩归档仍可用，撤回失效不可用（批量预取替代 120 次 N+1 查询）。"""
        self._scope(person_id, channel_key)
        rows = await self.db.query(
            "SELECT 'message:'||id AS source_id,ts AS occurred_at FROM messages WHERE channel_key=? AND COALESCE(recalled_at,0)=0 AND COALESCE(restored_at,0)=0 "
            "UNION ALL SELECT 'experience:'||id,occurred_at FROM experiences WHERE channel_key=? AND person_id=? "
            "AND COALESCE(invalidated_at,0)=0 ORDER BY occurred_at DESC,source_id DESC LIMIT 120",
            (channel_key, channel_key, person_id))
        if not rows:
            return []
        try:
            await self._check_private_owner(person_id, channel_key)
        except ValueError:
            return []
        candidate_ids = [row['source_id'] for row in rows]
        msg_ids = [sid[8:] for sid in candidate_ids if sid.startswith('message:')]
        exp_ids = [sid[11:] for sid in candidate_ids if sid.startswith('experience:')]
        msg_rows: dict[str, dict] = {}
        if msg_ids:
            marks = ','.join('?' * len(msg_ids))
            for r in await self.db.query(
                f'SELECT id, channel_key, role AS actor, content, ts AS occurred_at, sender_id, plugin_derived '
                f'FROM messages WHERE id IN ({marks}) AND COALESCE(recalled_at,0)=0 AND COALESCE(restored_at,0)=0',
                tuple(msg_ids),
            ):
                msg_rows[r['id']] = r
        exp_rows: dict[str, dict] = {}
        exp_msg_rows: dict[str, list[dict]] = {}
        if exp_ids:
            marks = ','.join('?' * len(exp_ids))
            for r in await self.db.query(
                f'SELECT id, channel_key, actor, content, outcome, occurred_at, person_id FROM experiences e '
                f'WHERE id IN ({marks}) AND COALESCE(invalidated_at,0)=0 AND NOT EXISTS '
                f'(SELECT 1 FROM experience_sources s LEFT JOIN messages m ON m.id=s.message_id '
                f'WHERE s.experience_id=e.id AND (m.id IS NULL OR COALESCE(m.recalled_at,0)>0 OR COALESCE(m.restored_at,0)>0))',
                tuple(exp_ids),
            ):
                exp_rows[r['id']] = r
            for r in await self.db.query(
                f'SELECT s.experience_id, m.role, m.content, m.plugin_derived FROM experience_sources s '
                f'JOIN messages m ON m.id=s.message_id WHERE s.experience_id IN ({marks})',
                tuple(exp_ids),
            ):
                exp_msg_rows.setdefault(r['experience_id'], []).append(r)
        platform = channel_key.split(':', 1)[0]
        senders = list(dict.fromkeys(
            str(r.get('sender_id') or '')
            for r in msg_rows.values()
            if r.get('actor') in {'user', 'human'}
        ))
        sender_bindings: dict[str, str] = {}
        if senders:
            marks = ','.join('?' * len(senders))
            for r in await self.db.query(
                f'SELECT external_id, person_id FROM bindings WHERE platform=? AND external_id IN ({marks})',
                (platform, *senders),
            ):
                sender_bindings[r['external_id']] = r['person_id']
        is_group = ':group:' in channel_key
        out = []
        for sid in candidate_ids:
            if sid.startswith('message:'):
                mid = sid[8:]
                mrow = msg_rows.get(mid)
                if mrow is None or mrow['actor'] == 'tool':
                    continue
                if is_plugin_source({'role': mrow['actor'], 'content': mrow['content'], 'plugin_derived': mrow['plugin_derived']}):
                    continue
                if mrow['actor'] in {'user', 'human'}:
                    sender = str(mrow.get('sender_id') or '')
                    owner = sender_bindings.get(sender, f'{platform}:{sender}')
                    if owner != person_id:
                        continue
                elif is_group:
                    continue
                source = {
                    'id': mrow['id'],
                    'channel_key': mrow['channel_key'],
                    'actor': mrow['actor'],
                    'content': mrow['content'],
                    'occurred_at': mrow['occurred_at'],
                    'source_id': sid,
                }
            else:
                eid = sid[11:]
                erow = exp_rows.get(eid)
                if erow is None or erow['actor'] == 'tool' or erow.get('person_id') != person_id:
                    continue
                if any(is_plugin_source(m) for m in exp_msg_rows.get(eid, [])):
                    continue
                if is_group and erow['actor'] not in {'user', 'human'}:
                    continue
                source = {
                    'id': erow['id'],
                    'channel_key': erow['channel_key'],
                    'actor': erow['actor'],
                    'content': erow['content'],
                    'outcome': erow['outcome'],
                    'occurred_at': erow['occurred_at'],
                    'source_id': sid,
                }
            out.append(source)
            if len(out) == 30:
                break
        return list(reversed(out))
