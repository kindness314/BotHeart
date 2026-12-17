"""SQLite 存储层（aiosqlite）。"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
from collections.abc import Coroutine
from contextlib import asynccontextmanager, closing
from datetime import date, datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, AsyncIterator
from uuid import uuid4

import aiosqlite

log = logging.getLogger(__name__)
_BUSY_TIMEOUT_MS = 15000
_WRITE_RETRY_DELAYS = (0.15, 0.4)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS persons (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  note TEXT DEFAULT '',
  created_at REAL,
  last_active_at REAL
);
CREATE TABLE IF NOT EXISTS bindings (
  platform TEXT NOT NULL,
  external_id TEXT NOT NULL,
  person_id TEXT NOT NULL,
  name TEXT DEFAULT '',
  is_owner INTEGER DEFAULT 0,
  PRIMARY KEY (platform, external_id)
);
CREATE TABLE IF NOT EXISTS companion_pairings (
  code_hash TEXT PRIMARY KEY,
  person_id TEXT NOT NULL,
  platform TEXT NOT NULL,
  account TEXT NOT NULL,
  expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS companion_devices (
  token_hash TEXT PRIMARY KEY,
  channel_id TEXT NOT NULL,
  person_id TEXT NOT NULL,
  platform TEXT NOT NULL,
  account TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS companion_receipts (
  channel_key TEXT NOT NULL,
  request_id TEXT NOT NULL,
  text_hash TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('pending','accepted','completed','rejected')),
  PRIMARY KEY (channel_key, request_id)
);
CREATE TABLE IF NOT EXISTS companion_attachments (
  id TEXT PRIMARY KEY,
  channel_key TEXT NOT NULL,
  name TEXT NOT NULL,
  mime TEXT NOT NULL,
  body BLOB NOT NULL,
  byte_count INTEGER NOT NULL,
  created_at REAL NOT NULL,
  request_id TEXT,
  message_id TEXT
);
CREATE INDEX IF NOT EXISTS companion_attachments_channel ON companion_attachments(channel_key);
CREATE INDEX IF NOT EXISTS companion_attachments_message ON companion_attachments(message_id);
CREATE TABLE IF NOT EXISTS study_tasks (
  id TEXT PRIMARY KEY,
  person_id TEXT NOT NULL,
  owner_channel TEXT NOT NULL,
  source TEXT NOT NULL CHECK (source IN ('app','qq')),
  request_id TEXT NOT NULL,
  subject TEXT NOT NULL,
  ends_at INTEGER NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('pending','started','stopped')),
  UNIQUE (person_id, owner_channel, source, request_id)
);
CREATE INDEX IF NOT EXISTS study_tasks_owner ON study_tasks(person_id, owner_channel);
CREATE TABLE IF NOT EXISTS messages (
  id TEXT PRIMARY KEY,
  channel_key TEXT NOT NULL,
  role TEXT NOT NULL,
  content TEXT,
  sender_id TEXT,
  sender_name TEXT,
  segments_json TEXT,
  ts REAL,
  platform_msg_id TEXT DEFAULT '',
  archived INTEGER DEFAULT 0,
  recalled_at REAL DEFAULT 0,        -- >0：显式撤证（与压缩的 archived 区分）
  restored_at REAL NOT NULL DEFAULT 0,
  plugin_derived INTEGER NOT NULL DEFAULT 0,
  origin TEXT NOT NULL DEFAULT '',
  experience_skip INTEGER DEFAULT 0  -- 迁移前已存在：不进入经历账本（禁止猜测回填）
);
CREATE TABLE IF NOT EXISTS message_trash (
  id TEXT PRIMARY KEY,
  channel_key TEXT NOT NULL,
  role TEXT NOT NULL,
  sender_id TEXT,
  platform_msg_id TEXT NOT NULL DEFAULT '',
  deleted_at REAL NOT NULL,
  recalled_at REAL NOT NULL DEFAULT 0,
  snapshot TEXT
);
CREATE INDEX IF NOT EXISTS idx_message_trash_page ON message_trash(channel_key, deleted_at DESC, id)
  WHERE snapshot IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_message_trash_platform ON message_trash(channel_key, platform_msg_id, role);
CREATE TABLE IF NOT EXISTS memories (
  id TEXT PRIMARY KEY,
  person_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  content TEXT NOT NULL,
  importance REAL,
  tags_json TEXT DEFAULT '[]',
  created_at REAL,
  last_access_at REAL DEFAULT 0,
  access_count INTEGER DEFAULT 0,
  source_channel TEXT DEFAULT '',
  source_message_id TEXT DEFAULT '',
  subject TEXT DEFAULT '',
  status TEXT DEFAULT 'active',
  supersedes_id TEXT DEFAULT '',
  source_type TEXT DEFAULT '',
  confidence REAL DEFAULT 1.0,
  embedded_at REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS memory_vector_deletions (
  memory_id TEXT PRIMARY KEY NOT NULL
);
CREATE TABLE IF NOT EXISTS pending_growth_retirements (
  experience_id TEXT PRIMARY KEY NOT NULL
);
CREATE TABLE IF NOT EXISTS person_profiles (
  person_id TEXT PRIMARY KEY,
  profile_json TEXT DEFAULT '',
  summary TEXT DEFAULT '',
  generated_at REAL DEFAULT 0,
  source_ts REAL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS person_profile_versions (
  id TEXT NOT NULL,
  revision INTEGER NOT NULL,
  person_id TEXT NOT NULL,
  channel_key TEXT NOT NULL,
  profile_json TEXT NOT NULL,
  source_ids_json TEXT NOT NULL DEFAULT '[]',
  created_at REAL NOT NULL,
  PRIMARY KEY (id, revision),
  UNIQUE (person_id, channel_key, revision)
);
CREATE INDEX IF NOT EXISTS idx_person_profile_scope
  ON person_profile_versions(person_id, channel_key, revision DESC);
CREATE TABLE IF NOT EXISTS channels (
  key TEXT PRIMARY KEY,
  platform TEXT,
  channel_type TEXT,
  channel_id TEXT,
  last_active REAL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS plugin_state (
  plugin TEXT PRIMARY KEY,
  enabled INTEGER DEFAULT 1
);
CREATE TABLE IF NOT EXISTS plugin_session_defaults (
  plugin TEXT PRIMARY KEY,
  allowed INTEGER NOT NULL CHECK (allowed IN (0,1))
);
CREATE TABLE IF NOT EXISTS plugin_session_overrides (
  plugin TEXT NOT NULL,
  channel_key TEXT NOT NULL,
  allowed INTEGER NOT NULL CHECK (allowed IN (0,1)),
  PRIMARY KEY (plugin, channel_key)
);
CREATE TABLE IF NOT EXISTS kv (
  key TEXT PRIMARY KEY,
  value TEXT
);
CREATE TABLE IF NOT EXISTS qq_requests (
  flag TEXT PRIMARY KEY,         -- OneBot request flag
  kind TEXT NOT NULL,            -- friend / group
  sub_type TEXT DEFAULT '',      -- group: add / invite
  user_id TEXT DEFAULT '',
  nickname TEXT DEFAULT '',
  group_id TEXT DEFAULT '',
  comment TEXT DEFAULT '',
  req_time REAL DEFAULT 0,
  status TEXT DEFAULT 'pending', -- pending / handled
  note TEXT DEFAULT '',
  created_at REAL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS approvals (
  id TEXT PRIMARY KEY,
  tool_name TEXT NOT NULL,
  args_json TEXT DEFAULT '{}',
  channel_key TEXT DEFAULT '',
  platform TEXT DEFAULT '',
  requester_id TEXT DEFAULT '',
  requester_name TEXT DEFAULT '',
  reason TEXT NOT NULL DEFAULT '',
  status TEXT DEFAULT 'pending',
  created_at REAL,
  decided_at REAL DEFAULT 0,
  decided_by TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS scheduled_tasks (
  id TEXT PRIMARY KEY,
  channel_key TEXT NOT NULL,
  kind TEXT NOT NULL,              -- once / daily
  run_at REAL DEFAULT 0,           -- once：触发时间戳
  time_of_day TEXT DEFAULT '',     -- daily：HH:MM
  last_fired_date TEXT DEFAULT '', -- daily：上次触发的 YYYY-MM-DD（防重复）
  content TEXT NOT NULL,
  created_by TEXT DEFAULT '',
  status TEXT DEFAULT 'active',    -- active / done / cancelled
  created_at REAL
);
CREATE TABLE IF NOT EXISTS reminder_deliveries (
  reminder_id TEXT NOT NULL,
  channel_key TEXT NOT NULL,
  scheduled_at REAL NOT NULL,
  recorded_at REAL NOT NULL,
  content TEXT NOT NULL,
  state TEXT NOT NULL,
  receipt TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (reminder_id, scheduled_at)
);
CREATE INDEX IF NOT EXISTS idx_reminder_delivery_channel
 ON reminder_deliveries(channel_key, scheduled_at DESC);
CREATE TABLE IF NOT EXISTS memory_generation_attempts (
  kind TEXT NOT NULL,
  scope TEXT NOT NULL,
  fingerprint TEXT NOT NULL,
  attempted_at REAL NOT NULL,
  PRIMARY KEY (kind, scope, fingerprint)
);
CREATE TABLE IF NOT EXISTS profile_generation_cache (
  person_id TEXT NOT NULL,
  fingerprint TEXT NOT NULL,
  profile_json TEXT NOT NULL,
  generated_at REAL NOT NULL,
  source_ts REAL NOT NULL,
  PRIMARY KEY (person_id, fingerprint)
);
CREATE TABLE IF NOT EXISTS compaction_attempt_sources (
  channel_key TEXT NOT NULL,
  message_id TEXT NOT NULL,
  PRIMARY KEY (channel_key, message_id)
);
CREATE TABLE IF NOT EXISTS experiences (
  id TEXT PRIMARY KEY,
  source_key TEXT NOT NULL UNIQUE,   -- 唯一来源键（消息为 msg:<id>），幂等摄取依据
  episode_id TEXT NOT NULL,          -- 同通道相邻互动 ≤30 分钟归同一 episode
  actor TEXT NOT NULL,               -- user / self / tool
  person_id TEXT DEFAULT '',         -- 关系范围；群聊为空，由 channel_key 界定
  channel_key TEXT NOT NULL,
  content TEXT DEFAULT '',
  outcome TEXT DEFAULT '',           -- 行动结果；对话经历为空
  occurred_at REAL NOT NULL,
  invalidated_at REAL DEFAULT 0      -- >0 表示来源已撤回，不再是有效证据
);
CREATE TABLE IF NOT EXISTS experience_sources (
  experience_id TEXT NOT NULL,
  message_id TEXT NOT NULL,
  PRIMARY KEY (experience_id, message_id)
);
CREATE TABLE IF NOT EXISTS growth_items (
  id TEXT PRIMARY KEY,
  person_id TEXT NOT NULL DEFAULT '',
  channel_key TEXT NOT NULL,
  content TEXT NOT NULL,
  content_key TEXT NOT NULL,        -- 归一化内容：同一上下文同一认识不重复建条目
  subject TEXT NOT NULL,            -- self / other
  scope TEXT NOT NULL DEFAULT 'relation',
  kind TEXT NOT NULL DEFAULT 'insight',  -- insight（暂时认识，不注入）/ trait（生效倾向）
  status TEXT NOT NULL DEFAULT 'candidate',  -- candidate / active / retired
  condition TEXT DEFAULT '',        -- 反例修正后的适用范围（空=无条件）
  retired_reason TEXT DEFAULT '',   -- 显式退役理由（反例/撤回/用户纠正，不混为自然遗忘）
  revision INTEGER NOT NULL DEFAULT 1,
  fingerprint TEXT DEFAULT '',      -- 建立该条目的反思输入指纹（同输入重放时回取）
  review_sig TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  UNIQUE(channel_key, person_id, subject, scope, content_key)
);
CREATE TABLE IF NOT EXISTS growth_evidence (
  item_id TEXT NOT NULL,
  experience_id TEXT NOT NULL,
  role TEXT NOT NULL,               -- support / counter：支持还是反例
  revision INTEGER NOT NULL DEFAULT 1,
  fingerprint TEXT DEFAULT '',      -- 该证据由哪次反思装入（防止重复累计支持）
  added_at REAL NOT NULL,
  PRIMARY KEY (item_id, experience_id, role)
);
CREATE TABLE IF NOT EXISTS growth_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  item_id TEXT NOT NULL,
  revision INTEGER NOT NULL,
  kind TEXT NOT NULL,               -- created / evidence / 状态变更（后续任务）
  detail TEXT DEFAULT '',
  created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS growth_reflections (
  id TEXT PRIMARY KEY,
  person_id TEXT NOT NULL DEFAULT '',
  channel_key TEXT NOT NULL,
  fingerprint TEXT NOT NULL,
  status TEXT NOT NULL,             -- completed / invalid / failed / duplicate / skipped
  reason TEXT DEFAULT '',
  input_count INTEGER DEFAULT 0,
  item_count INTEGER DEFAULT 0,
  created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS growth_progress (
  experience_id TEXT PRIMARY KEY,   -- 经历稳定 id：处理进度的唯一身份（不用时间水位）
  channel_key TEXT NOT NULL,        -- 与经历一致的关系范围，便于隔离查询与导出
  person_id TEXT NOT NULL,          -- 一对一关系；群聊经历不登记
  state TEXT NOT NULL,              -- pending（未执行/门禁阻塞）/ attempted（已请求不重试）/ done / partial（只反思了截断内容）
  reason TEXT DEFAULT '',
  updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_growth_progress_context
  ON growth_progress(channel_key, person_id, state);
-- 高频查询索引（IF NOT EXISTS：旧库启动时自动补齐）
CREATE INDEX IF NOT EXISTS idx_messages_channel_ts ON messages(channel_key, ts);
CREATE INDEX IF NOT EXISTS idx_experiences_channel_ts ON experiences(channel_key, occurred_at);
CREATE INDEX IF NOT EXISTS idx_experiences_person_ts ON experiences(person_id, occurred_at);
CREATE INDEX IF NOT EXISTS idx_experience_sources_message ON experience_sources(message_id);
CREATE INDEX IF NOT EXISTS idx_memories_person_status ON memories(person_id, status, created_at);
CREATE INDEX IF NOT EXISTS idx_approvals_status ON approvals(status, created_at);
CREATE INDEX IF NOT EXISTS idx_bindings_person ON bindings(person_id);
CREATE INDEX IF NOT EXISTS idx_growth_items_context ON growth_items(channel_key, person_id, status);
CREATE INDEX IF NOT EXISTS idx_growth_evidence_experience ON growth_evidence(experience_id);
CREATE INDEX IF NOT EXISTS idx_growth_reflections_fingerprint ON growth_reflections(fingerprint);
-- ---- 阅读塑造初始气质 ----
CREATE TABLE IF NOT EXISTS reading_works (
  id TEXT PRIMARY KEY, title TEXT NOT NULL, author TEXT NOT NULL, kind TEXT NOT NULL,
  tags TEXT DEFAULT '', risk TEXT NOT NULL DEFAULT 'low', text_source TEXT NOT NULL DEFAULT 'summary_only',
  status TEXT NOT NULL DEFAULT 'planned', created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS reading_work_notes (
  work_id TEXT PRIMARY KEY, core_conflict TEXT DEFAULT '', setting TEXT DEFAULT '',
  conclusion TEXT DEFAULT '', open_questions TEXT DEFAULT '', created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS reading_viewpoints (
  id TEXT PRIMARY KEY, work_id TEXT NOT NULL, claim TEXT NOT NULL, source TEXT NOT NULL,
  speaker TEXT DEFAULT '', context TEXT DEFAULT '', created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS reading_tensions (
  id TEXT PRIMARY KEY, work_id TEXT NOT NULL, viewpoint_a TEXT NOT NULL, viewpoint_b TEXT NOT NULL,
  nature TEXT DEFAULT '', handling TEXT DEFAULT '', created_at REAL NOT NULL);
-- 仅记录新版本明确完成的原文块，不推断历史笔记的来源。
CREATE TABLE IF NOT EXISTS reading_ingested_chunks (
  work_id TEXT NOT NULL, text_hash TEXT NOT NULL, result TEXT NOT NULL,
  created_at REAL NOT NULL, PRIMARY KEY(work_id, text_hash));
CREATE TABLE IF NOT EXISTS reading_ingest_segments (
  work_id TEXT NOT NULL, segment_id TEXT NOT NULL, content_hash TEXT NOT NULL,
  PRIMARY KEY(work_id, segment_id));
CREATE TABLE IF NOT EXISTS reading_candidates (
  id TEXT PRIMARY KEY, content TEXT NOT NULL, content_key TEXT NOT NULL UNIQUE,
  boundary TEXT DEFAULT '', counterexample TEXT DEFAULT '',
  support_works TEXT DEFAULT '', support_viewpoints TEXT DEFAULT '',
  status TEXT NOT NULL DEFAULT 'candidate', revision INTEGER NOT NULL DEFAULT 1,
  retired_reason TEXT DEFAULT '', rejected_reason TEXT DEFAULT '',
  created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS reading_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, candidate_id TEXT DEFAULT '', work_id TEXT DEFAULT '',
  kind TEXT NOT NULL, detail TEXT DEFAULT '', created_at REAL NOT NULL);
-- 语义评审记录：模型意见（allow/review/reject）与人工生命周期是两条轴。
-- candidate_id 为 NULL 表示语义拒绝没有建立候选；content 留存当时送审的倾向摘要。
-- failure_kind 空串＝模型真实结论，非空＝这一轮评审执行失败/输出不可信（fail closed）。
CREATE TABLE IF NOT EXISTS reading_reviews (
  id TEXT PRIMARY KEY, candidate_id TEXT, verdict TEXT NOT NULL,
  reason TEXT DEFAULT '', failure_kind TEXT DEFAULT '', content TEXT DEFAULT '',
  created_at REAL NOT NULL);
-- 心的回应：把聚合材料转成开放问题，保存心的原话与人工决定。
-- 一次模型回答只是当次表达，不等于稳定人格；只有人工 decision 才影响后续流程。
CREATE TABLE IF NOT EXISTS reading_reflections (
  id TEXT PRIMARY KEY, topic TEXT DEFAULT '', question TEXT NOT NULL,
  context TEXT DEFAULT '', answer TEXT DEFAULT '', answer_kind TEXT DEFAULT '',
  model TEXT DEFAULT '', status TEXT NOT NULL DEFAULT 'open',
  error TEXT DEFAULT '', decision TEXT DEFAULT '', decision_reason TEXT DEFAULT '',
  revision INTEGER NOT NULL DEFAULT 1,
  created_at REAL NOT NULL, updated_at REAL NOT NULL);
-- 心的自我总结：由她自己的回应归纳而来，必须人工确认后才有后续用途。
CREATE TABLE IF NOT EXISTS reading_self_summaries (
  id TEXT PRIMARY KEY, content TEXT NOT NULL, source_count INTEGER NOT NULL,
  source_ids TEXT DEFAULT '', model TEXT DEFAULT '', status TEXT NOT NULL DEFAULT 'pending',
  note TEXT DEFAULT '', revision INTEGER NOT NULL DEFAULT 1,
  created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_reading_self_summaries_created
  ON reading_self_summaries(created_at, id);
-- 心的回答被重答前的旧版本：重答不覆盖历史，原话与当时的决定一并保留。
CREATE TABLE IF NOT EXISTS reading_reflection_archive (
  id TEXT PRIMARY KEY, reflection_id TEXT NOT NULL, answer TEXT NOT NULL,
  answer_kind TEXT DEFAULT '', model TEXT DEFAULT '', decision TEXT DEFAULT '',
  decision_reason TEXT DEFAULT '', reason TEXT DEFAULT '',
  answered_at REAL, archived_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_reading_reflection_archive_ref
  ON reading_reflection_archive(reflection_id, archived_at);
-- 人设修订：每一版人设都留完整 YAML；非人工直改必须 pending → 人工 approved 才落盘。
CREATE TABLE IF NOT EXISTS persona_revisions (
  id TEXT PRIMARY KEY, content TEXT NOT NULL, content_sha TEXT NOT NULL,
  base_sha TEXT DEFAULT '', author TEXT NOT NULL, note TEXT DEFAULT '',
  status TEXT NOT NULL, decision_note TEXT DEFAULT '', revision INTEGER NOT NULL DEFAULT 1,
  decided_at REAL, created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_persona_revisions_created ON persona_revisions(created_at, id);
CREATE INDEX IF NOT EXISTS idx_reading_reflections_created ON reading_reflections(created_at, id);
CREATE INDEX IF NOT EXISTS idx_reading_viewpoints_work ON reading_viewpoints(work_id);
CREATE INDEX IF NOT EXISTS idx_reading_candidates_status ON reading_candidates(status);
CREATE INDEX IF NOT EXISTS idx_reading_events_candidate ON reading_events(candidate_id);
CREATE INDEX IF NOT EXISTS idx_reading_events_work ON reading_events(work_id);
CREATE INDEX IF NOT EXISTS idx_reading_candidates_created ON reading_candidates(created_at, id);
CREATE INDEX IF NOT EXISTS idx_reading_reviews_created ON reading_reviews(created_at, id);
CREATE INDEX IF NOT EXISTS idx_reading_reviews_verdict ON reading_reviews(verdict, created_at, id);
-- 一条候选只在建立时评审一次：唯一索引让「候选的评审」无歧义，也挡住重复写入
CREATE UNIQUE INDEX IF NOT EXISTS idx_reading_reviews_candidate
  ON reading_reviews(candidate_id) WHERE candidate_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS identity_links (
  person_a TEXT NOT NULL, person_b TEXT NOT NULL, created_at REAL NOT NULL,
  PRIMARY KEY(person_a, person_b)
);
"""


def _check_schema_version(version: int) -> int:
    latest = _MIGRATIONS[-1][0]
    if not 0 <= version <= latest:
        raise RuntimeError(f'SQLite schema version {version} is unsupported (supported: 0–{latest})')
    return version


async def _schema_version(conn: aiosqlite.Connection) -> int:
    async with conn.execute('PRAGMA user_version') as cursor:
        row = await cursor.fetchone()
    return _check_schema_version(row[0])


async def _execute_schema(conn: aiosqlite.Connection, schema: str) -> None:
    # executescript() commits implicitly. complete_statement() handles trigger bodies.
    statement = ''
    for line in schema.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            async with conn.execute(statement):
                pass
            statement = ''
    if statement.strip():
        raise sqlite3.OperationalError('Incomplete SQLite migration statement')


async def _finish_sqlite_operation(operation: Coroutine[Any, Any, None]) -> None:
    # Cancellation does not stop operations already queued in the SQLite worker.
    # Keep the connection alive and locked until the worker finishes with it.
    work = asyncio.create_task(operation)
    try:
        await asyncio.shield(work)
    except asyncio.CancelledError:
        while not work.done():
            try:
                await asyncio.shield(work)
            except asyncio.CancelledError:
                continue
        work.result()
        raise


@asynccontextmanager
async def _immediate_transaction(conn: aiosqlite.Connection) -> AsyncIterator[None]:
    committed = False
    try:
        async with conn.execute('BEGIN IMMEDIATE'):
            pass
        yield
        await _finish_sqlite_operation(conn.commit())
        committed = True
    except BaseException:
        if not committed and conn.in_transaction:
            await _finish_sqlite_operation(conn.rollback())
        raise


async def _enable_wal(conn: aiosqlite.Connection) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _BUSY_TIMEOUT_MS / 1000
    while True:
        try:
            async with conn.execute('PRAGMA journal_mode=WAL') as cursor:
                row = await cursor.fetchone()
            mode = str(row[0]).lower() if row and row[0] else ""
            return mode == "wal"
        except sqlite3.OperationalError as exc:
            # SQLite can skip the busy handler when concurrent openers upgrade journal mode.
            if exc.sqlite_errorcode & 0xFF != sqlite3.SQLITE_BUSY or loop.time() >= deadline:
                raise
            await asyncio.sleep(0.05)


class DB:

    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        self._conn: aiosqlite.Connection | None = None
        self._read_conn: aiosqlite.Connection | None = None
        self._tx_conn: aiosqlite.Connection | None = None
        self._tx_owner: asyncio.Task[Any] | None = None
        self._tx_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()

    async def init(self) -> None:
        if self.in_transaction:
            raise RuntimeError('Cannot initialize SQLite from inside a transaction')
        async with self._tx_lock:
            async with self._write_lock:
                await self._close_connections()
                Path(self.path).parent.mkdir(parents=True, exist_ok=True)
                conn = await aiosqlite.connect(self.path)
                read_conn: aiosqlite.Connection | None = None
                try:
                    conn.row_factory = aiosqlite.Row
                    current = await _schema_version(conn)
                    await conn.execute(f'PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}')
                    wal_enabled = await _enable_wal(conn)
                    await conn.execute('PRAGMA synchronous=NORMAL')
                    await conn.execute('PRAGMA temp_store=MEMORY')
                    await conn.execute('PRAGMA cache_size=-16000')
                    await self._run_migrations(conn, current)
                    async with _immediate_transaction(conn):
                        await self._ensure_usage_report_requests(conn)
                        await self._ensure_self_evolution(conn)
                    await self._attach_reading_corpus(conn)
                    if self.path and self.path != ':memory:' and wal_enabled:
                        read_conn = await aiosqlite.connect(self.path)
                        read_conn.row_factory = aiosqlite.Row
                        await read_conn.execute(f'PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}')
                        await read_conn.execute('PRAGMA query_only=ON')
                        await read_conn.execute('PRAGMA temp_store=MEMORY')
                        await read_conn.execute('PRAGMA cache_size=-16000')
                        await self._attach_reading_corpus(read_conn)
                except BaseException:
                    if read_conn is not None:
                        await _finish_sqlite_operation(read_conn.close())
                    await _finish_sqlite_operation(conn.close())
                    raise
                self._conn = conn
                self._read_conn = read_conn
                if os.name != 'nt' and self.path and self.path != ':memory:':
                    try:
                        os.chmod(self.path, 0o600)
                    except OSError:
                        pass
        log.info('数据库就绪: %s', self.path)

    async def _attach_reading_corpus(self, conn: aiosqlite.Connection) -> None:
        """如存在独立阅读语料库 reading_corpus.sqlite3，则透明挂载，保持主库轻量化。"""
        if not self.path or self.path == ':memory:':
            return
        corpus_path = Path(self.path).parent / 'reading_corpus.sqlite3'
        if not corpus_path.is_file():
            return
        try:
            await conn.execute('ATTACH DATABASE ? AS reading_corpus', (str(corpus_path),))
        except Exception:
            log.warning('挂载阅读语料库失败: %s', corpus_path, exc_info=True)

    async def _ensure_usage_report_requests(self, conn: aiosqlite.Connection) -> None:
        # Keep additive feature tables readable by older releases without a schema version bump.
        await _execute_schema(conn, '''
            CREATE TABLE IF NOT EXISTS usage_report_request_grants (device_id TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS usage_report_requests (
                id TEXT PRIMARY KEY, channel_key TEXT NOT NULL, person_id TEXT NOT NULL,
                source_id TEXT NOT NULL, start TEXT NOT NULL, end TEXT NOT NULL,
                status TEXT CHECK (status IN ('sent', 'uncertain')),
                UNIQUE (channel_key, person_id, source_id)
            );
            CREATE TABLE IF NOT EXISTS usage_report_request_devices (
                device_id TEXT NOT NULL, request_id TEXT NOT NULL, PRIMARY KEY (device_id, request_id)
            );
        ''')
        await conn.execute('''
            CREATE TRIGGER IF NOT EXISTS delete_device_usage_report_requests AFTER DELETE ON companion_devices
            BEGIN
                DELETE FROM usage_report_request_grants WHERE device_id=OLD.id;
            END
        ''')
        await conn.execute('''
            CREATE TRIGGER IF NOT EXISTS revoke_device_usage_report_requests AFTER DELETE ON usage_report_request_grants
            BEGIN
                DELETE FROM usage_report_request_devices WHERE device_id=OLD.device_id;
            END
        ''')
        for name, event in (
            ('delete', 'AFTER DELETE ON bindings'),
            ('change', '''AFTER UPDATE OF platform,external_id,person_id,is_owner ON bindings
                WHEN OLD.platform IS NOT NEW.platform OR OLD.external_id IS NOT NEW.external_id
                    OR OLD.person_id IS NOT NEW.person_id OR (OLD.is_owner=1 AND NEW.is_owner IS NOT 1)'''),
        ):
            await conn.execute(f'''
                CREATE TRIGGER IF NOT EXISTS {name}_binding_usage_report_grants {event}
                BEGIN
                    DELETE FROM usage_report_request_grants WHERE device_id IN (
                        SELECT id FROM companion_devices WHERE person_id=OLD.person_id AND (
                            (OLD.platform='companion' AND channel_id=OLD.external_id)
                            OR (OLD.is_owner=1 AND platform=OLD.platform AND account=OLD.external_id)
                        )
                    );
                END
            ''')

    async def _ensure_self_evolution(self, conn: aiosqlite.Connection) -> None:
        await _execute_schema(conn, '''
            CREATE TABLE IF NOT EXISTS self_evolution_snapshots (
                id TEXT PRIMARY KEY,
                created_at REAL NOT NULL,
                tool_ok_24h INTEGER NOT NULL DEFAULT 0,
                tool_fail_24h INTEGER NOT NULL DEFAULT 0,
                adopted_reflections INTEGER NOT NULL DEFAULT 0,
                autonomous_reads INTEGER NOT NULL DEFAULT 0,
                active_growth INTEGER NOT NULL DEFAULT 0,
                active_memories INTEGER NOT NULL DEFAULT 0,
                db_size_kb INTEGER NOT NULL DEFAULT 0,
                capabilities_json TEXT NOT NULL DEFAULT '{}'
            );
            CREATE INDEX IF NOT EXISTS idx_self_evolution_snapshots_created
                ON self_evolution_snapshots(created_at DESC);
            CREATE TABLE IF NOT EXISTS self_evolution_milestones (
                id TEXT PRIMARY KEY,
                category TEXT NOT NULL DEFAULT 'upgrade',
                summary TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'owner',
                created_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_self_evolution_milestones_created
                ON self_evolution_milestones(created_at DESC);
        ''')

    async def _run_migrations(self, conn: aiosqlite.Connection, current: int) -> None:
        snapshot_checked = False
        for version, name, migrate in _MIGRATIONS:
            if current >= version:
                continue
            async with _immediate_transaction(conn):
                # Other DB instances may have migrated while we waited for the write lock.
                current = await _schema_version(conn)
                if current >= version:
                    continue
                if not snapshot_checked:
                    await self._backup_before_migration(conn, current)
                    snapshot_checked = True
                await migrate(self, conn)
                await conn.execute(f'PRAGMA user_version={version}')
            log.info('SQLite migration %d (%s) applied', version, name)

    async def _backup_before_migration(self, conn: aiosqlite.Connection, version: int) -> None:
        async with conn.execute("SELECT 1 FROM sqlite_schema WHERE name NOT GLOB 'sqlite_*' LIMIT 1") as cursor:
            if await cursor.fetchone() is None:
                return
        # A separate reader copies the committed state while this connection holds the write lock.
        stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
        directory = Path(self.path).parent / 'backups'
        await self._publish_snapshot(directory / f'pre-migrate-v{version}-{stamp}-{uuid4().hex}.db')

    async def _migrate_baseline(self, conn: aiosqlite.Connection) -> None:
        await _execute_schema(conn, _SCHEMA)
        # ALTER guards support both unversioned databases and the fresh baseline schema.
        for alter in (
            "ALTER TABLE messages ADD COLUMN archived INTEGER DEFAULT 0",
            "ALTER TABLE messages ADD COLUMN platform_msg_id TEXT DEFAULT ''",
            "ALTER TABLE memories ADD COLUMN source_message_id TEXT DEFAULT ''",
            "ALTER TABLE memories ADD COLUMN subject TEXT DEFAULT ''",
            "ALTER TABLE memories ADD COLUMN source_type TEXT DEFAULT ''",
            "ALTER TABLE memories ADD COLUMN confidence REAL DEFAULT 1.0",
            "ALTER TABLE messages ADD COLUMN recalled_at REAL DEFAULT 0",
            "ALTER TABLE messages ADD COLUMN restored_at REAL NOT NULL DEFAULT 0",
            "ALTER TABLE message_trash ADD COLUMN sender_id TEXT",
            "ALTER TABLE messages ADD COLUMN experience_skip INTEGER DEFAULT 0",
            "ALTER TABLE messages ADD COLUMN plugin_derived INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE messages ADD COLUMN origin TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE messages ADD COLUMN inbound_phase TEXT",
            "ALTER TABLE messages ADD COLUMN inbound_digest TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE messages ADD COLUMN inbound_trigger TEXT NOT NULL DEFAULT 'message'",
            "ALTER TABLE messages ADD COLUMN inbound_mentioned INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE memory_generation_attempts ADD COLUMN state TEXT NOT NULL DEFAULT 'attempted'",
            "ALTER TABLE memory_generation_attempts ADD COLUMN failures INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE growth_items ADD COLUMN kind TEXT NOT NULL DEFAULT 'insight'",
            "ALTER TABLE growth_items ADD COLUMN condition TEXT DEFAULT ''",
            "ALTER TABLE growth_items ADD COLUMN retired_reason TEXT DEFAULT ''",
            "ALTER TABLE growth_items ADD COLUMN review_sig TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE reading_candidates ADD COLUMN rejected_reason TEXT DEFAULT ''",
            "ALTER TABLE approvals ADD COLUMN reason TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE approvals ADD COLUMN dispatch_state TEXT",
            "ALTER TABLE scheduled_tasks ADD COLUMN weekdays TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE scheduled_tasks ADD COLUMN until_date TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE scheduled_tasks ADD COLUMN origin TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE scheduled_tasks ADD COLUMN valid_until REAL NOT NULL DEFAULT 0",
            "ALTER TABLE scheduled_tasks ADD COLUMN created_by_id TEXT NOT NULL DEFAULT ''",
        ):
            try:
                await conn.execute(alter)
            except aiosqlite.OperationalError as exc:
                if 'duplicate column name' not in str(exc).lower():
                    raise
        async with conn.execute('PRAGMA table_info(memories)') as cursor:
            memory_columns = {column['name'] for column in await cursor.fetchall()}
        if 'embedded_at' not in memory_columns:
            await conn.execute('ALTER TABLE memories ADD COLUMN embedded_at REAL NOT NULL DEFAULT 0')
        await _execute_schema(conn, '''
            CREATE TRIGGER IF NOT EXISTS invalidate_summary_on_message_delete
                AFTER DELETE ON messages BEGIN
                    DELETE FROM kv WHERE key='compacted:' || OLD.channel_key;
                END;
            CREATE TRIGGER IF NOT EXISTS invalidate_summary_on_message_recall
                AFTER UPDATE OF recalled_at ON messages
                WHEN COALESCE(OLD.recalled_at,0)=0 AND NEW.recalled_at>0 BEGIN
                    DELETE FROM kv WHERE key='compacted:' || OLD.channel_key;
                END;
            CREATE INDEX IF NOT EXISTS idx_memories_vectors_pending ON memories(created_at,id)
                WHERE status='active' AND embedded_at=0;
            CREATE TRIGGER IF NOT EXISTS trg_memories_vector_delete AFTER DELETE ON memories
                BEGIN INSERT OR IGNORE INTO memory_vector_deletions VALUES(OLD.id); END;
            CREATE TRIGGER IF NOT EXISTS trg_memories_vector_insert AFTER INSERT ON memories
                WHEN NEW.status='active'
                BEGIN DELETE FROM memory_vector_deletions WHERE memory_id=NEW.id; END;
            CREATE TRIGGER IF NOT EXISTS trg_memories_vector_update
                AFTER UPDATE OF status,person_id,content ON memories
                WHEN OLD.status IS NOT NEW.status OR OLD.person_id IS NOT NEW.person_id OR OLD.content IS NOT NEW.content
                BEGIN
                    UPDATE memories SET embedded_at=0 WHERE id=NEW.id;
                    INSERT OR IGNORE INTO memory_vector_deletions SELECT NEW.id WHERE NEW.status IS NOT 'active';
                    DELETE FROM memory_vector_deletions WHERE memory_id=NEW.id AND NEW.status='active';
                END;
        ''')
        async with conn.execute('PRAGMA table_info(messages)') as cursor:
            message_columns = {column['name'] for column in await cursor.fetchall()}
        if 'consolidated_at' not in message_columns:
            await conn.execute('ALTER TABLE messages ADD COLUMN consolidated_at REAL NOT NULL DEFAULT 0')
            async with conn.execute("SELECT value FROM kv WHERE key='last_consolidated_ts'") as cursor:
                row = await cursor.fetchone()
            try:
                cutoff = float(row[0]) if row and row[0] else None
            except ValueError:
                cutoff = None
            if cutoff is None:
                await conn.execute('UPDATE messages SET consolidated_at=1')
            else:
                await conn.execute('UPDATE messages SET consolidated_at=1 WHERE ts <= ?', (cutoff,))
        await conn.execute('''
            CREATE INDEX IF NOT EXISTS idx_messages_unconsolidated ON messages(ts,id)
            WHERE consolidated_at=0 AND archived=0 AND channel_key NOT LIKE 'console:%'
        ''')
        async with conn.execute('PRAGMA table_info(companion_devices)') as cursor:
            device_columns = {column['name'] for column in await cursor.fetchall()}
        if 'id' not in device_columns:
            await conn.execute("ALTER TABLE companion_devices ADD COLUMN id TEXT NOT NULL DEFAULT ''")
            await conn.execute('ALTER TABLE companion_devices ADD COLUMN created_at REAL NOT NULL DEFAULT 0')
            await conn.execute('ALTER TABLE companion_devices ADD COLUMN last_seen_at REAL NOT NULL DEFAULT 0')
            await conn.execute("UPDATE companion_devices SET id=lower(hex(randomblob(16))), created_at=unixepoch(),last_seen_at=unixepoch()")
        await conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_companion_device_id ON companion_devices(id)')
        if 'label' not in device_columns:
            await conn.execute("ALTER TABLE companion_devices ADD COLUMN label TEXT NOT NULL DEFAULT ''")
        async with conn.execute('PRAGMA table_info(companion_receipts)') as cursor:
            receipt_columns = {column['name'] for column in await cursor.fetchall()}
        if 'created_at' not in receipt_columns:
            await conn.execute('ALTER TABLE companion_receipts ADD COLUMN created_at REAL NOT NULL DEFAULT 0')
            await conn.execute('UPDATE companion_receipts SET created_at=unixepoch()')
        await conn.execute('CREATE INDEX IF NOT EXISTS idx_companion_receipts_terminal_age '
                           "ON companion_receipts(created_at) WHERE status IN ('completed','rejected')")
        await self._record_experience_boundary(conn)

    async def _migrate_message_indexes(self, conn: aiosqlite.Connection) -> None:
        await conn.execute('CREATE INDEX IF NOT EXISTS idx_messages_chan_pmid ON messages(channel_key, platform_msg_id)')
        await conn.execute('CREATE INDEX IF NOT EXISTS idx_messages_pmid ON messages(platform_msg_id)')

    async def _migrate_companion_attachments(self, conn: aiosqlite.Connection) -> None:
        start = _SCHEMA.index('CREATE TABLE IF NOT EXISTS companion_attachments')
        end = _SCHEMA.index('CREATE TABLE IF NOT EXISTS study_tasks', start)
        await _execute_schema(conn, _SCHEMA[start:end])

    async def _migrate_companion_attachment_cleanup(self, conn: aiosqlite.Connection) -> None:
        await conn.execute(
            'DELETE FROM companion_attachments WHERE message_id IS NOT NULL AND NOT EXISTS ('
            'SELECT 1 FROM messages m WHERE m.id=companion_attachments.message_id '
            'AND m.channel_key=companion_attachments.channel_key AND COALESCE(m.recalled_at,0)=0) '
            'AND NOT EXISTS (SELECT 1 FROM message_trash t WHERE t.id=companion_attachments.message_id '
            'AND t.channel_key=companion_attachments.channel_key AND t.snapshot IS NOT NULL AND t.recalled_at=0)'
        )
        await conn.execute('''
            CREATE TRIGGER companion_attachments_message_deleted AFTER DELETE ON messages
            WHEN NOT EXISTS (SELECT 1 FROM message_trash WHERE id=OLD.id AND channel_key=OLD.channel_key
                             AND snapshot IS NOT NULL AND recalled_at=0)
            BEGIN
                DELETE FROM companion_attachments WHERE message_id=OLD.id;
            END
        ''')
        await conn.execute('''
            CREATE TRIGGER companion_attachments_message_recalled AFTER UPDATE OF recalled_at ON messages
            WHEN COALESCE(OLD.recalled_at,0)=0 AND NEW.recalled_at>0
            BEGIN
                DELETE FROM companion_attachments WHERE message_id=NEW.id;
            END
        ''')
        await conn.execute('''
            CREATE TRIGGER companion_attachments_trash_withdrawn AFTER UPDATE OF snapshot,recalled_at ON message_trash
            WHEN NEW.snapshot IS NULL OR NEW.recalled_at>0
            BEGIN
                DELETE FROM companion_attachments WHERE message_id=NEW.id;
            END
        ''')
        await conn.execute('''
            CREATE TRIGGER companion_attachments_trash_deleted AFTER DELETE ON message_trash
            WHEN NOT EXISTS (SELECT 1 FROM messages WHERE id=OLD.id AND channel_key=OLD.channel_key
                             AND COALESCE(recalled_at,0)=0)
            BEGIN
                DELETE FROM companion_attachments WHERE message_id=OLD.id;
            END
        ''')

    async def _migrate_approval_results(self, conn: aiosqlite.Connection) -> None:
        await conn.execute("ALTER TABLE approvals ADD COLUMN result_text TEXT NOT NULL DEFAULT ''")
        await conn.execute('ALTER TABLE approvals ADD COLUMN result_state TEXT')
        await conn.execute("CREATE INDEX idx_approval_results_queued ON approvals(id) WHERE result_state='queued'")

    async def _migrate_hot_path_indexes(self, conn: aiosqlite.Connection) -> None:
        async def _cols(table: str) -> set[str]:
            async with conn.execute(f'PRAGMA table_info({table})') as cursor:
                return {column['name'] for column in await cursor.fetchall()}

        index_specs = (
            ('memories', {'source_channel', 'source_message_id', 'person_id'},
             'CREATE INDEX IF NOT EXISTS idx_memories_source_lookup '
             'ON memories(source_channel, source_message_id, person_id)'),
            ('memories', {'person_id', 'status', 'importance', 'created_at'},
             'CREATE INDEX IF NOT EXISTS idx_memories_person_status_imp '
             'ON memories(person_id, status, importance DESC, created_at DESC)'),
            ('memories', {'person_id', 'kind', 'subject', 'status'},
             'CREATE INDEX IF NOT EXISTS idx_memories_person_kind_subj '
             'ON memories(person_id, kind, subject, status)'),
            ('memories', {'source_type', 'source_channel', 'status'},
             'CREATE INDEX IF NOT EXISTS idx_memories_source_type_chan '
             'ON memories(source_type, source_channel, status)'),
            ('messages', {'sender_id', 'channel_key'},
             'CREATE INDEX IF NOT EXISTS idx_messages_sender_chan '
             'ON messages(sender_id, channel_key)'),
            ('messages', {'archived', 'role', 'ts'},
             'CREATE INDEX IF NOT EXISTS idx_messages_archived_role_ts '
             'ON messages(archived, role, ts)'),
            ('messages', {'consolidated_at', 'ts'},
             'CREATE INDEX IF NOT EXISTS idx_messages_pending_consolidation '
             'ON messages(ts, id) WHERE consolidated_at=0'),
            ('scheduled_tasks', {'status', 'run_at'},
             'CREATE INDEX IF NOT EXISTS idx_scheduled_tasks_due '
             'ON scheduled_tasks(status, run_at)'),
            ('experiences', {'channel_key', 'episode_id', 'occurred_at'},
             'CREATE INDEX IF NOT EXISTS idx_experiences_chan_ep_ts '
             'ON experiences(channel_key, episode_id, occurred_at)'),
        )
        col_cache: dict[str, set[str]] = {}
        for table, required, ddl in index_specs:
            if table not in col_cache:
                col_cache[table] = await _cols(table)
            if required <= col_cache[table]:
                await conn.execute(ddl)

    async def _restore_legacy_importance(self, conn: aiosqlite.Connection) -> None:
        # These automatic producers kept the baseline in confidence or used a fixed score.
        await conn.execute(
            "UPDATE memories SET importance=confidence WHERE kind='semantic' AND source_type='summary' "
            "AND confidence BETWEEN 0 AND 1 AND importance < confidence"
        )
        await conn.execute(
            "UPDATE memories SET importance=0.6 WHERE kind='semantic' AND source_type='compaction' AND importance < 0.6"
        )

    async def _record_experience_boundary(self, conn: aiosqlite.Connection) -> None:
        """登记经历账本的迁移边界（kv 存 JSON 复合游标）并标出迁移前的消息。

        边界取迁移时最后一条消息的 (ts, id)；迁移前已存在的消息一律标
        `experience_skip=1`（旧 archived 分不清压缩与撤回，禁止猜测回填）。
        摄取按 (ts, id) 稳定分页，因此迁移后即使时间戳回退（时钟回拨、掉线补推、
        导入旧数据），只要消息是迁移后新写入的就仍会被摄取，不会被边界永久挡住。
        """
        async with conn.execute("SELECT value FROM kv WHERE key='experience_boundary'") as cursor:
            if await cursor.fetchone() is not None:
                return
        # 上一版的单一时间水位：沿用原值作边界，避免把迁移后的新消息误标为不回填
        async with conn.execute("SELECT value FROM kv WHERE key='experience_capture_ts'") as cursor:
            legacy = await cursor.fetchone()
        boundary_id = ""
        if legacy is not None and legacy[0]:
            boundary_ts = float(legacy[0])
            async with conn.execute('SELECT MAX(id) FROM messages WHERE ts = ?', (boundary_ts,)) as cursor:
                row = await cursor.fetchone()
            boundary_id = (row[0] or "") if row else ""
            await conn.execute("DELETE FROM kv WHERE key='experience_capture_ts'")
        else:
            async with conn.execute(
                'SELECT ts, id FROM messages WHERE ts IS NOT NULL ORDER BY ts DESC, id DESC LIMIT 1'
            ) as cursor:
                row = await cursor.fetchone()
            boundary_ts = float(row[0]) if row else 0.0
            boundary_id = (row[1] or "") if row else ""
        await conn.execute(
            "INSERT OR IGNORE INTO kv(key, value) VALUES('experience_boundary', ?)",
            (json.dumps({"ts": boundary_ts, "id": boundary_id}, ensure_ascii=False),),
        )
        # 迁移前已存在的消息（含与边界同 ts 的）不进入经历账本
        await conn.execute(
            "UPDATE messages SET experience_skip=1 WHERE ts IS NOT NULL"
            " AND (ts < ? OR (ts = ? AND id <= ?))",
            (boundary_ts, boundary_ts, boundary_id),
        )

    async def close(self) -> None:
        if self.in_transaction:
            raise RuntimeError('Cannot close SQLite from inside a transaction')
        async with self._tx_lock:
            async with self._write_lock:
                await self._close_connections()

    async def _close_connections(self) -> None:
        tx, self._tx_conn = self._tx_conn, None
        read_conn, self._read_conn = self._read_conn, None
        conn, self._conn = self._conn, None
        try:
            if tx is not None:
                await _finish_sqlite_operation(tx.close())
        finally:
            try:
                if read_conn is not None:
                    await _finish_sqlite_operation(read_conn.close())
            finally:
                if conn is not None:
                    await _finish_sqlite_operation(conn.close())

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("数据库未初始化，请先调用 await db.init()")
        return self._conn

    @asynccontextmanager
    async def snapshot(self) -> AsyncIterator[aiosqlite.Connection]:
        source = Path(self.path).resolve().as_uri() + '?mode=ro'
        async with aiosqlite.connect(source, uri=True) as reader:
            reader.row_factory = aiosqlite.Row
            await reader.execute('BEGIN')
            yield reader

    async def copy_snapshot(self, target: Path) -> None:
        source = Path(self.path).resolve().as_uri() + '?mode=ro'
        async with aiosqlite.connect(source, uri=True) as reader, aiosqlite.connect(target) as backup:
            await _finish_sqlite_operation(reader.backup(backup, pages=256))
            async with backup.execute('PRAGMA quick_check') as cursor:
                if (await cursor.fetchone()) != ('ok',):
                    raise RuntimeError('SQLite 快照完整性检查失败')

    async def backup_daily(self, directory: Path, *, day: date | None = None) -> Path:
        target = directory / f'botheart-{day or date.today():%Y-%m-%d}.sqlite3'
        if target.exists():
            return target
        await self._publish_snapshot(target)
        snapshots = sorted(directory.glob('botheart-????-??-??.sqlite3'), reverse=True)
        for expired in snapshots[7:]:
            expired.unlink(missing_ok=True)
        return target

    async def backup_manual(self, directory: Path) -> Path:
        """Atomically replace the latest on-demand snapshot."""
        target = directory / 'botheart-manual.sqlite3'
        await self._publish_snapshot(target)
        return target

    async def _publish_snapshot(self, target: Path) -> None:
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.name != 'nt':
            try:
                os.chmod(target.parent, 0o700)
            except OSError:
                pass
        with NamedTemporaryFile(dir=target.parent, delete=False) as temp:
            staged = Path(temp.name)
        try:
            await self.copy_snapshot(staged)
            if os.name != 'nt':
                try:
                    os.chmod(staged, 0o600)
                except OSError:
                    pass
            staged.replace(target)
        finally:
            staged.unlink(missing_ok=True)

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator["DB"]:
        """把多条写语句合成一个事务：要么全部生效，要么全部回滚。

        专用连接由事务锁串行复用，只有发起事务的任务可以访问未提交的数据。
        同一任务内的嵌套调用复用最外层事务，回滚责任归最外层。
        事务内不要等待其他任务写入数据库，或调用模型、网络。
        """
        if self.in_transaction:
            yield self
            return
        async with self._tx_lock:
            async with self._write_lock:
                base_conn = self.conn
                if self.path == ':memory:':
                    conn = base_conn
                else:
                    if self._tx_conn is None:
                        conn = await aiosqlite.connect(self.path)
                        try:
                            conn.row_factory = aiosqlite.Row
                            await conn.execute(f'PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}')
                            await conn.execute('PRAGMA synchronous=NORMAL')
                            await conn.execute('PRAGMA temp_store=MEMORY')
                            await conn.execute('PRAGMA cache_size=-16000')
                            await self._attach_reading_corpus(conn)
                        except BaseException:
                            await conn.close()
                            raise
                        self._tx_conn = conn
                    conn = self._tx_conn
                try:
                    async with _immediate_transaction(conn):
                        self._tx_owner = asyncio.current_task()
                        try:
                            yield self
                        finally:
                            self._tx_owner = None
                except BaseException:
                    if conn.in_transaction and conn is not base_conn:
                        self._tx_conn = None
                        await _finish_sqlite_operation(conn.close())
                    raise

    @property
    def in_transaction(self) -> bool:
        return self._tx_owner is not None and self._tx_owner is asyncio.current_task()

    def _transaction_connection(self) -> aiosqlite.Connection | None:
        if not self.in_transaction:
            return None
        return self._conn if self.path == ':memory:' else self._tx_conn

    @staticmethod
    def _is_locked_error(exc: BaseException) -> bool:
        msg = str(exc).lower()
        return isinstance(exc, sqlite3.OperationalError) and ("locked" in msg or "busy" in msg)

    async def _run_write(self, op):
        tx = self._transaction_connection()
        if tx is not None:
            return await op(tx, False)
        async with self._write_lock:
            for attempt in range(len(_WRITE_RETRY_DELAYS) + 1):
                try:
                    return await op(self.conn, True)
                except sqlite3.OperationalError as exc:
                    # 无论当前是否已观测到 in_transaction，均无条件排队回滚，确保释放写锁前排空 worker 中未提交写入
                    await _finish_sqlite_operation(self.conn.rollback())
                    if not self._is_locked_error(exc) or attempt >= len(_WRITE_RETRY_DELAYS):
                        raise
                    await asyncio.sleep(_WRITE_RETRY_DELAYS[attempt])
                except BaseException:
                    await _finish_sqlite_operation(self.conn.rollback())
                    raise

    async def execute_schema(self, script: str) -> None:
        """在写锁保护下执行 DDL 脚本，避免 executescript 隐式 COMMIT 与并发写竞态（R9-13）。"""
        tx = self._transaction_connection()
        if tx is not None:
            await _execute_schema(tx, script)
            return
        async with self._write_lock:
            if self.conn.in_transaction:
                await _finish_sqlite_operation(self.conn.rollback())
            await self.conn.executescript(script)

    async def execute(self, sql: str, params: tuple = ()) -> int:
        """执行写操作，返回 lastrowid。"""
        async def _op(conn: aiosqlite.Connection, commit: bool) -> int:
            cur = await conn.execute(sql, params)
            try:
                lastrowid = cur.lastrowid or 0
            finally:
                close = getattr(cur, "close", None)
                if close is not None:
                    await close()
            if commit:
                await conn.commit()
            return lastrowid
        return await self._run_write(_op)

    async def execute_mod(self, sql: str, params: tuple = ()) -> int:
        """执行写操作，返回受影响行数（条件更新判成败用）。"""
        async def _op(conn: aiosqlite.Connection, commit: bool) -> int:
            cur = await conn.execute(sql, params)
            try:
                rowcount = cur.rowcount
            finally:
                close = getattr(cur, "close", None)
                if close is not None:
                    await close()
            if commit:
                await conn.commit()
            return rowcount
        return await self._run_write(_op)

    async def execute_many(self, sql: str, seq: list[tuple]) -> None:
        async def _op(conn: aiosqlite.Connection, commit: bool) -> None:
            cur = await conn.executemany(sql, seq)
            close = getattr(cur, "close", None)
            if close is not None:
                await close()
            if commit:
                await conn.commit()
        await self._run_write(_op)

    async def query(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        conn = self._transaction_connection()
        if conn is None:
            _ = self.conn
            conn = self._read_conn or self.conn
        async with conn.execute(sql, params) as cur:
            rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def query_one(self, sql: str, params: tuple = ()) -> dict[str, Any] | None:
        rows = await self.query(sql, params)
        return rows[0] if rows else None

    # ---- KV 便捷方法 ----
    async def kv_get(self, key: str) -> str | None:
        row = await self.query_one("SELECT value FROM kv WHERE key=?", (key,))
        return row["value"] if row else None

    async def kv_set(self, key: str, value: str) -> None:
        await self.execute(
            "INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )


_MIGRATIONS = (
    (1, 'baseline', DB._migrate_baseline),
    (2, 'message lookup indexes', DB._migrate_message_indexes),
    (3, 'restore legacy memory importance', DB._restore_legacy_importance),
    (4, 'companion attachments', DB._migrate_companion_attachments),
    (5, 'companion attachment cleanup', DB._migrate_companion_attachment_cleanup),
    (6, 'approval results', DB._migrate_approval_results),
    (7, 'hot path query indexes', DB._migrate_hot_path_indexes),
)


def dumps_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False)


def loads_json(s: str | None, default: Any = None) -> Any:
    if not s:
        return default
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        return default


def _verify_file(path: Path) -> int:
    if path.stat().st_size == 0:
        raise RuntimeError('SQLite snapshot is empty')
    source = path.resolve().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(source, uri=True)) as reader:
        reader.execute('BEGIN')
        version = _check_schema_version(reader.execute('PRAGMA user_version').fetchone()[0])
        if reader.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
            raise RuntimeError('SQLite integrity check failed')
    return version


def _main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description='Offline SQLite snapshot verification')
    parser.add_argument('command', choices=['verify'])
    parser.add_argument('file', type=Path)
    args = parser.parse_args()
    try:
        version = _verify_file(args.file)
    except (OSError, RuntimeError, sqlite3.Error) as exc:
        parser.exit(1, f'{exc}\n')
    print(f'SQLite integrity check passed (schema version {version})')


if __name__ == '__main__':
    _main()
