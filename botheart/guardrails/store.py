"""独立同步 SQLite；门禁与事故写入之间没有事件循环让出点。"""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any
from datetime import datetime, timezone
from uuid import uuid4


class GuardrailStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.transaction() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY CHECK(id=1), incident_id TEXT, epoch INTEGER NOT NULL DEFAULT 0)")
            conn.execute("INSERT OR IGNORE INTO state(id) VALUES(1)")
            conn.execute("CREATE TABLE IF NOT EXISTS prices (id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT NOT NULL)")
            conn.execute("CREATE TABLE IF NOT EXISTS incidents (id TEXT PRIMARY KEY, created_at TEXT NOT NULL, payload TEXT NOT NULL)")
            conn.execute("CREATE TABLE IF NOT EXISTS calls (id TEXT PRIMARY KEY, created_at TEXT NOT NULL, payload TEXT NOT NULL)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_calls_created_at ON calls(created_at DESC)")
            conn.execute("CREATE TABLE IF NOT EXISTS cost_control (id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL)")
            conn.execute("INSERT OR IGNORE INTO cost_control(id,enabled) VALUES(1,1)")
            conn.execute("CREATE TABLE IF NOT EXISTS provider_cost_control (provider TEXT PRIMARY KEY, enabled INTEGER NOT NULL)")

    @contextmanager
    def transaction(self):
        conn = sqlite3.connect(self.path, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def state(conn) -> tuple[dict[str, Any] | None, int]:
        row = conn.execute("SELECT incident_id, epoch FROM state WHERE id=1").fetchone()
        incident = None
        if row["incident_id"]:
            saved = conn.execute("SELECT payload FROM incidents WHERE id=?", (row["incident_id"],)).fetchone()
            if saved is None:
                raise RuntimeError("guardrails incident state is inconsistent")
            incident = json.loads(saved["payload"])
        return incident, row["epoch"]

    @staticmethod
    def put_call(conn, payload: dict) -> None:
        conn.execute(
            "INSERT INTO calls(id,created_at,payload) VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload",
            (payload["id"], payload["created_at"], json.dumps(payload, ensure_ascii=False)),
        )

    def load(self) -> tuple[dict | None, int, list[dict]]:
        with self.transaction() as conn:
            incident, epoch = self.state(conn)
            prices = conn.execute("SELECT payload FROM prices WHERE id=1").fetchone()
            return incident, epoch, json.loads(prices["payload"]) if prices else []

    def recover_pending(self, *, lock_on_interrupted: bool = False) -> int:
        """进程退出时未结算的请求标为 interrupted；默认仅记录审计，不锁死全局门禁。"""
        with self.transaction() as conn:
            rows = conn.execute("SELECT payload FROM calls WHERE json_extract(payload,'$.status')='in_flight'").fetchall()
            pending = [json.loads(row[0]) for row in rows]
            billable = [row for row in pending if row["billable"]]
            incident, _ = self.state(conn)
            if lock_on_interrupted and billable and incident is None:
                incident = {"id": uuid4().hex, "created_at": datetime.now(timezone.utc).isoformat(), "reason": "interrupted_requests", "cost_cny": None, "basis": "unknown", "in_flight": [row["id"] for row in billable], "resumed_at": None, "resumed_by": None, "resume_note": None}
                conn.execute("INSERT INTO incidents(id,created_at,payload) VALUES(?,?,?)", (incident["id"], incident["created_at"], json.dumps(incident, ensure_ascii=False)))
                conn.execute("UPDATE state SET incident_id=? WHERE id=1 AND incident_id IS NULL", (incident["id"],))
            for row in pending:
                row["status"] = "interrupted"
                if lock_on_interrupted and row["billable"] and incident is not None:
                    row["incident_id"] = incident["id"]
                self.put_call(conn, row)
            return len(billable)

    def prune_calls(self, max_rows: int = 5000) -> int:
        """保留最近 max_rows 条已结算调用记录，防止 guardrails.sqlite3 无限膨胀。"""
        keep = max(200, int(max_rows))
        with self.transaction() as conn:
            cur = conn.execute(
                "DELETE FROM calls WHERE json_extract(payload,'$.status')!='in_flight' "
                "AND rowid NOT IN (SELECT rowid FROM calls ORDER BY created_at DESC, rowid DESC LIMIT ?)",
                (keep,),
            )
            return cur.rowcount or 0

    def history(self) -> tuple[list[dict], list[dict]]:
        with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as conn:
            incidents = [json.loads(row[0]) for row in conn.execute("SELECT payload FROM incidents ORDER BY created_at DESC, rowid DESC LIMIT 100")]
            calls = [json.loads(row[0]) for row in conn.execute("SELECT payload FROM calls ORDER BY created_at DESC, rowid DESC LIMIT 100")]
        return incidents, calls

    def replace_prices(self, prices: list[dict]) -> None:
        with self.transaction() as conn:
            conn.execute("INSERT INTO prices(id,payload) VALUES(1,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload", (json.dumps(prices, ensure_ascii=False),))

    def cost_enabled(self) -> bool:
        with self.transaction() as conn:
            return bool(conn.execute("SELECT enabled FROM cost_control WHERE id=1").fetchone()[0])

    def set_cost_enabled(self, enabled: bool) -> None:
        with self.transaction() as conn:
            conn.execute("UPDATE cost_control SET enabled=? WHERE id=1", (int(enabled),))

    def provider_cost_enabled(self) -> dict[str, bool]:
        with self.transaction() as conn:
            return {row["provider"]: bool(row["enabled"]) for row in conn.execute("SELECT provider, enabled FROM provider_cost_control")}

    def set_provider_cost_enabled(self, provider: str, enabled: bool) -> None:
        with self.transaction() as conn:
            conn.execute("INSERT INTO provider_cost_control(provider,enabled) VALUES(?,?) ON CONFLICT(provider) DO UPDATE SET enabled=excluded.enabled", (provider, int(enabled)))

    def resume(self, incident_id: str, note: str, actor: str, timestamp: str) -> None:
        with self.transaction() as conn:
            incident, _ = self.state(conn)
            if incident is None or incident["id"] != incident_id:
                raise ValueError("事故编号已过时，请刷新后核实当前事故")
            incident.update(resumed_at=timestamp, resumed_by=actor, resume_note=note)
            conn.execute("UPDATE incidents SET payload=? WHERE id=?", (json.dumps(incident, ensure_ascii=False), incident_id))
            conn.execute("UPDATE state SET incident_id=NULL, epoch=epoch+1 WHERE id=1 AND incident_id=?", (incident_id,))
