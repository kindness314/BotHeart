"""SQLite 存储层（aiosqlite）。"""
from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, AsyncIterator

import aiosqlite

log = logging.getLogger(__name__)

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
  experience_skip INTEGER DEFAULT 0  -- 迁移前已存在：不进入经历账本（禁止猜测回填）
);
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
  confidence REAL DEFAULT 1.0
);
CREATE TABLE IF NOT EXISTS person_profiles (
  person_id TEXT PRIMARY KEY,
  profile_json TEXT DEFAULT '',
  summary TEXT DEFAULT '',
  generated_at REAL DEFAULT 0,
  source_ts REAL DEFAULT 0
);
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
"""
class DB:

    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        self._conn: aiosqlite.Connection | None = None
        # 事务连接（ContextVar：只对发起事务的任务可见）。事务走独立连接，其他协程
        # 的读写仍在主连接上，不会被事务吸收，也看不到未提交的行。
        self._tx_conn: ContextVar[aiosqlite.Connection | None] = ContextVar(
            "db_tx_conn", default=None
        )
    async def init(self) -> None:
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        if self._conn is not None:
            # 重复初始化（迁移验证/热重启）不能泄漏旧连接：aiosqlite 工作线程会残留
            await self._conn.close()
            self._conn = None
        self._conn = await aiosqlite.connect(self.path)
        self._conn.row_factory = aiosqlite.Row
        # WAL：读写并发不互锁（聊天写入频繁，默认 journal 模式高并发会锁库）；
        # busy_timeout：写锁竞争时等待而非立即报 database is locked
        await self._conn.execute("PRAGMA journal_mode=WAL")
        await self._conn.execute("PRAGMA busy_timeout=5000")
        await self._conn.execute("PRAGMA synchronous=NORMAL")
        await self._conn.executescript(_SCHEMA)
        # 兼容旧库：新增列在旧库中不存在时补上
        for alter in (
            "ALTER TABLE messages ADD COLUMN archived INTEGER DEFAULT 0",
            "ALTER TABLE messages ADD COLUMN platform_msg_id TEXT DEFAULT ''",
            "ALTER TABLE memories ADD COLUMN source_message_id TEXT DEFAULT ''",
            "ALTER TABLE memories ADD COLUMN subject TEXT DEFAULT ''",
            "ALTER TABLE memories ADD COLUMN source_type TEXT DEFAULT ''",
            "ALTER TABLE memories ADD COLUMN confidence REAL DEFAULT 1.0",
            "ALTER TABLE messages ADD COLUMN recalled_at REAL DEFAULT 0",
            "ALTER TABLE messages ADD COLUMN experience_skip INTEGER DEFAULT 0",
            "ALTER TABLE growth_items ADD COLUMN kind TEXT NOT NULL DEFAULT 'insight'",
            "ALTER TABLE growth_items ADD COLUMN condition TEXT DEFAULT ''",
            "ALTER TABLE growth_items ADD COLUMN retired_reason TEXT DEFAULT ''",
        ):
            try:
                await self._conn.execute(alter)
            except aiosqlite.OperationalError:
                pass  # 列已存在
        await self._record_experience_boundary()
        await self._conn.commit()
        log.info("数据库就绪: %s", self.path)

    async def _record_experience_boundary(self) -> None:
        """登记经历账本的迁移边界（kv 存 JSON 复合游标）并标出迁移前的消息。

        边界取迁移时最后一条消息的 (ts, id)；迁移前已存在的消息一律标
        `experience_skip=1`（旧 archived 分不清压缩与撤回，禁止猜测回填）。
        摄取按 (ts, id) 稳定分页，因此迁移后即使时间戳回退（时钟回拨、掉线补推、
        导入旧数据），只要消息是迁移后新写入的就仍会被摄取，不会被边界永久挡住。
        """
        cur = await self._conn.execute("SELECT value FROM kv WHERE key='experience_boundary'")
        if await cur.fetchone() is not None:
            return
        # 上一版的单一时间水位：沿用原值作边界，避免把迁移后的新消息误标为不回填
        cur = await self._conn.execute("SELECT value FROM kv WHERE key='experience_capture_ts'")
        legacy = await cur.fetchone()
        boundary_id = ""
        if legacy is not None and legacy[0]:
            boundary_ts = float(legacy[0])
            cur = await self._conn.execute("SELECT MAX(id) FROM messages WHERE ts = ?", (boundary_ts,))
            row = await cur.fetchone()
            boundary_id = (row[0] or "") if row else ""
            await self._conn.execute("DELETE FROM kv WHERE key='experience_capture_ts'")
        else:
            cur = await self._conn.execute(
                "SELECT ts, id FROM messages WHERE ts IS NOT NULL ORDER BY ts DESC, id DESC LIMIT 1"
            )
            row = await cur.fetchone()
            boundary_ts = float(row[0]) if row else 0.0
            boundary_id = (row[1] or "") if row else ""
        await self._conn.execute(
            "INSERT OR IGNORE INTO kv(key, value) VALUES('experience_boundary', ?)",
            (json.dumps({"ts": boundary_ts, "id": boundary_id}, ensure_ascii=False),),
        )
        # 迁移前已存在的消息（含与边界同 ts 的）不进入经历账本
        await self._conn.execute(
            "UPDATE messages SET experience_skip=1 WHERE ts IS NOT NULL"
            " AND (ts < ? OR (ts = ? AND id <= ?))",
            (boundary_ts, boundary_ts, boundary_id),
        )

    async def close(self) -> None:
        if self._conn:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("数据库未初始化，请先调用 await db.init()")
        return self._conn

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator["DB"]:
        """把多条写语句合成一个事务：要么全部生效，要么全部回滚。

        事务在**独立连接**上执行（WAL + busy_timeout），本任务内的 execute/query
        自动路由到该连接；其他协程仍走主连接，既不会被事务吸收提交/回滚，也读不到
        未提交的行。事务期间其他协程的写会在写锁上等待（busy_timeout），因此事务体
        必须短小，不要在里面调模型/网络。

        嵌套调用复用最外层事务（不再 BEGIN/COMMIT），回滚责任归最外层。
        注意：不要在事务内 create_task（子任务会继承本任务的 ContextVar，从而共享
        同一事务连接）。
        """
        if self._tx_conn.get() is not None:
            yield self
            return
        conn = await aiosqlite.connect(self.path)
        conn.row_factory = aiosqlite.Row
        token = self._tx_conn.set(conn)
        try:
            await conn.execute("PRAGMA busy_timeout=5000")
            await conn.execute("PRAGMA synchronous=NORMAL")
            await conn.execute("BEGIN IMMEDIATE")
            try:
                yield self
            except BaseException:
                await conn.rollback()
                raise
            else:
                await conn.commit()
        finally:
            self._tx_conn.reset(token)
            await conn.close()

    def _writer(self) -> aiosqlite.Connection:
        """当前任务应使用的连接：事务内用独立连接，其余用主连接。"""
        tx = self._tx_conn.get()
        return tx if tx is not None else self.conn

    async def execute(self, sql: str, params: tuple = ()) -> int:
        """执行写操作，返回 lastrowid。"""
        tx = self._tx_conn.get()
        conn = tx if tx is not None else self.conn
        cur = await conn.execute(sql, params)
        if tx is None:
            await conn.commit()
        return cur.lastrowid or 0

    async def execute_mod(self, sql: str, params: tuple = ()) -> int:
        """执行写操作，返回受影响行数（条件更新判成败用）。"""
        tx = self._tx_conn.get()
        conn = tx if tx is not None else self.conn
        cur = await conn.execute(sql, params)
        if tx is None:
            await conn.commit()
        return cur.rowcount

    async def execute_many(self, sql: str, seq: list[tuple]) -> None:
        tx = self._tx_conn.get()
        conn = tx if tx is not None else self.conn
        await conn.executemany(sql, seq)
        if tx is None:
            await conn.commit()

    async def query(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        cur = await self._writer().execute(sql, params)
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


def dumps_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False)


def loads_json(s: str | None, default: Any = None) -> Any:
    if not s:
        return default
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        return default
