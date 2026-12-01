"""NapCat → QQ 官方 bot 通道数据改写脚本的行为测试（临时库 + 真实 schema）。

口径（迁移计划任务 4）：
1. ``plan_rewrite`` 只读；CLI 不加 ``--apply`` 绝不写库。
2. ``apply_rewrite`` 单事务改写全部通道级表（含生成去重表）+ kv 三键；人级数据不动。
3. 唯一约束冲突、目标 kv 异值 → 抛 ``MigrationConflict`` 且库保持原样。
4. 目标 kv 同值 → 记录并删旧键；目标 ``channels`` 行已存在 → 合并并记录；
   生成尝试改写后与目标行主键相同 → 删旧行并记录。
5. 群通道、其他平台、仅前缀相同的键一律不动。
"""
import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

import scripts.migrate_napcat_to_qqbot as migration
from botheart.core.db import _SCHEMA as CORE_SCHEMA
from botheart.tasks.store import _SCHEMA as TASKS_SCHEMA
from scripts.migrate_napcat_to_qqbot import (
    CHANNEL_COLUMNS,
    MigrationConflict,
    apply_rewrite,
    main,
    plan_rewrite,
    write_manifest,
)

OLD = "qq:private:10001"
NEW = "qqbot:private:OPENID_A"
# 不该被碰的键：同号的群、其他平台、仅前缀相同的另一个私聊
GROUP = "qq:group:10001"
OTHER_PLATFORM = "discord:private:10001"
NEAR = "qq:private:100011"

# 通道级表清单故意不引用脚本里的常量：
# 脚本漏表会在这里被抓到。
CHANNEL_TABLES = [
    ("messages", "channel_key"),
    ("message_trash", "channel_key"),
    ("channels", "key"),
    ("compaction_attempt_sources", "channel_key"),
    ("memory_generation_attempts", "scope"),
    ("experiences", "channel_key"),
    ("growth_items", "channel_key"),
    ("growth_progress", "channel_key"),
    ("growth_reflections", "channel_key"),
    ("memories", "source_channel"),
    ("scheduled_tasks", "channel_key"),
    ("approvals", "channel_key"),
    ("tasks", "source_channel"),
]
KV_PREFIXES = ("", "compacted:", "init:")
SUMMARY_TEXT = "摘要正文-不得出现在报告里"


# ---------------------------------------------------------------- 夹具辅助
def _make_db(tmp_path: Path, name: str = "botheart.db", *, with_tasks: bool = True) -> Path:
    path = tmp_path / name
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(CORE_SCHEMA)
        if with_tasks:  # tasks 表由 TaskStore.init() 另行建表，不在核心 schema 里
            conn.executescript(TASKS_SCHEMA)
        conn.commit()
    return path


def _seed_channel(
    conn: sqlite3.Connection,
    key: str,
    tag: str,
    *,
    last_active: float = 500.0,
    with_tasks: bool = True,
) -> None:
    """给一个通道键在每张通道级表 + kv 三键里播入最小行。"""
    platform, channel_type, channel_id = key.split(":", 2)
    for i in range(3):
        conn.execute(
            "INSERT INTO messages(id, channel_key, role, content, ts) VALUES(?,?,?,?,?)",
            (f"m_{tag}_{i}", key, "user", f"消息{i}", 100.0 + i),
        )
    for suffix, snapshot in (("retained", '{"content":"recoverable text"}'), ("permanent", None)):
        conn.execute(
            "INSERT INTO message_trash(id, channel_key, role, platform_msg_id, deleted_at, snapshot)"
            " VALUES(?,?,?,?,?,?)",
            (f"trash_{tag}_{suffix}", key, "user", f"napcat_{tag}_{suffix}", 200.0, snapshot),
        )
    conn.execute(
        "INSERT INTO channels(key, platform, channel_type, channel_id, last_active)"
        " VALUES(?,?,?,?,?)",
        (key, platform, channel_type, channel_id, last_active),
    )
    for i in range(2):
        conn.execute(
            "INSERT INTO compaction_attempt_sources(channel_key, message_id) VALUES(?,?)",
            (key, f"m_{tag}_{i}"),
        )
        conn.execute(
            "INSERT INTO experiences(id, source_key, episode_id, actor, person_id, channel_key,"
            " content, occurred_at) VALUES(?,?,?,?,?,?,?,?)",
            (f"e_{tag}_{i}", f"msg:m_{tag}_{i}", f"ep_{tag}", "user", "p_owner", key, "经历", 100.0 + i),
        )
        conn.execute(
            "INSERT INTO growth_progress(experience_id, channel_key, person_id, state, updated_at)"
            " VALUES(?,?,?,?,?)",
            (f"e_{tag}_{i}", key, "p_owner", "done", 1.0),
        )
    conn.execute(
        "INSERT INTO growth_items(id, person_id, channel_key, content, content_key, subject,"
        " scope, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
        (f"g_{tag}", "p_owner", key, "喜欢安静", "喜欢安静", "other", "relation", 1.0, 1.0),
    )
    conn.execute(
        "INSERT INTO growth_reflections(id, person_id, channel_key, fingerprint, status,"
        " created_at) VALUES(?,?,?,?,?,?)",
        (f"r_{tag}", "p_owner", key, f"fp_{tag}", "completed", 1.0),
    )
    conn.execute(
        "INSERT INTO memories(id, person_id, kind, content, importance, created_at,"
        " source_channel) VALUES(?,?,?,?,?,?,?)",
        (f"mem_{tag}", "p_owner", "fact", "记忆", 0.5, 1.0, key),
    )
    conn.execute(
        "INSERT INTO scheduled_tasks(id, channel_key, kind, content, created_at)"
        " VALUES(?,?,?,?,?)",
        (f"s_{tag}", key, "daily", "喝水", 1.0),
    )
    conn.execute(
        "INSERT INTO approvals(id, tool_name, channel_key, platform, created_at)"
        " VALUES(?,?,?,?,?)",
        (f"ap_{tag}", "sandbox_exec", key, platform, 1.0),
    )
    if with_tasks:
        conn.execute(
            "INSERT INTO tasks(id, title, source_channel, assignee_person_id, created_at,"
            " updated_at) VALUES(?,?,?,?,?,?)",
            (f"t_{tag}", "任务", key, "p_owner", 1.0, 1.0),
        )
    # 生成去重：compaction 的 scope 是通道键本身，其余三种是 通道键:person_id
    conn.executemany(
        "INSERT INTO memory_generation_attempts(kind, scope, fingerprint, attempted_at)"
        " VALUES(?,?,?,?)",
        [
            ("compaction", key, f"fp_c_{tag}", 1.0),
            ("summary", f"{key}:p_owner", f"fp_s_{tag}", 1.0),
            ("reflection", f"{key}:p_owner", f"fp_r_{tag}", 1.0),
            ("growth_review", f"{key}:p_owner", f"fp_g_{tag}", 1.0),
        ],
    )
    conn.executemany(
        "INSERT INTO kv(key, value) VALUES(?,?)",
        [
            (key, "0"),
            (f"compacted:{key}", json.dumps({"summary": SUMMARY_TEXT}, ensure_ascii=False)),
            (f"init:{key}", "1700000000.0"),
        ],
    )
    conn.commit()


def _seed_people(conn: sqlite3.Connection) -> None:
    conn.execute("INSERT INTO persons(id, name, created_at) VALUES('p_owner', '主人', 1.0)")
    conn.executemany(
        "INSERT INTO bindings(platform, external_id, person_id, is_owner) VALUES(?,?,?,1)",
        [("qq", "10001", "p_owner"), ("qqbot", "OPENID_A", "p_owner")],
    )
    conn.execute("INSERT INTO person_profiles(person_id, summary) VALUES('p_owner', '画像')")
    # 人级的生成去重（scope 是 person_id）：不属于任何通道
    conn.execute(
        "INSERT INTO memory_generation_attempts(kind, scope, fingerprint, attempted_at)"
        " VALUES('profile', 'p_owner', 'fp_p', 1.0)"
    )
    conn.commit()


def _rows(conn: sqlite3.Connection, table: str, column: str, key: str) -> list[dict]:
    """某通道键名下的行。在 Python 里按键筛选，不复用脚本的 SQL 条件。"""
    cur = conn.execute(f"SELECT * FROM {table} ORDER BY rowid")
    names = [d[0] for d in cur.description]
    rows = [dict(zip(names, row)) for row in cur.fetchall()]
    if table == "memory_generation_attempts":  # scope：通道键本身，或 通道键:person_id
        return [r for r in rows if r[column] == key or r[column].startswith(key + ":")]
    return [r for r in rows if r[column] == key]


def _attempts(conn: sqlite3.Connection) -> list[tuple]:
    return conn.execute(
        "SELECT kind, scope, fingerprint, attempted_at FROM memory_generation_attempts"
        " ORDER BY kind, scope, fingerprint"
    ).fetchall()


def _add_attempts(conn: sqlite3.Connection, rows: list[tuple]) -> None:
    conn.executemany(
        "INSERT INTO memory_generation_attempts(kind, scope, fingerprint, attempted_at)"
        " VALUES(?,?,?,?)",
        rows,
    )
    conn.commit()


def _kv(conn: sqlite3.Connection, key: str) -> dict[str, str]:
    """某通道键名下存在的 kv：{前缀: 值}。"""
    out = {}
    for prefix in KV_PREFIXES:
        row = conn.execute("SELECT value FROM kv WHERE key=?", (prefix + key,)).fetchone()
        if row is not None:
            out[prefix] = row[0]
    return out


def _channel_state(conn: sqlite3.Connection, key: str) -> dict:
    state = {table: _rows(conn, table, column, key) for table, column in CHANNEL_TABLES}
    state["kv"] = _kv(conn, key)
    return state


def _snapshot(path: Path) -> dict[str, list[tuple]]:
    """全库**已提交**内容：新开连接读，看不到任何未提交改动。"""
    with closing(sqlite3.connect(path)) as conn:
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
            )
        ]
        return {
            table: sorted(conn.execute(f"SELECT * FROM {table}").fetchall(), key=repr)
            for table in tables
        }


def _cells_containing(conn: sqlite3.Connection, needle: str) -> set[str]:
    """全库扫描：哪些表还有单元格包含 needle（不依赖任何表清单）。"""
    hits = set()
    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    for table in tables:
        for column in [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]:
            found = conn.execute(
                f'SELECT COUNT(*) FROM {table} WHERE instr(CAST("{column}" AS TEXT), ?) > 0',
                (needle,),
            ).fetchone()[0]
            if found:
                hits.add(table)
    return hits


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ---------------------------------------------------------------- 测试
def test_plan_reports_counts_without_writing(tmp_path, capsys):
    path = _make_db(tmp_path)
    with closing(sqlite3.connect(path)) as conn:
        _seed_channel(conn, OLD, "old")
        _seed_channel(conn, GROUP, "grp")
        expected_rows = {t: len(_rows(conn, t, c, OLD)) for t, c in CHANNEL_TABLES}
        expected_rows["kv"] = len(_kv(conn, OLD))
    assert all(expected_rows.values()), expected_rows
    before, digest = _snapshot(path), _digest(path)

    with closing(sqlite3.connect(path)) as conn:
        plan = plan_rewrite(conn, OLD, NEW)
        assert conn.total_changes == 0
        assert not conn.in_transaction
    assert plan["rows"] == expected_rows
    assert plan["mapping"] == [[OLD, NEW]]
    assert plan["conflicts"] == []
    assert plan["blocked"] is False
    assert plan["missing_tables"] == []
    assert _snapshot(path) == before

    # CLI：不带模式参数就是 dry-run；显式 --dry-run 等价。都不写库。
    manifest = tmp_path / "plan.json"
    base = ["--db", str(path), "--old", OLD, "--new", NEW]
    assert main([*base, "--manifest", str(manifest)]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["mode"] == "dry-run"
    assert printed["applied"] is False
    assert printed["rows"] == expected_rows
    assert "updated" not in printed
    assert main([*base, "--dry-run"]) == 0
    capsys.readouterr()
    assert _snapshot(path) == before
    assert _digest(path) == digest

    recorded = json.loads(manifest.read_text(encoding="utf-8"))
    assert recorded["generated_at"]
    assert recorded["mapping"] == [[OLD, NEW]]
    assert recorded["rows"] == expected_rows
    assert recorded["applied"] is False

    # 旧库缺少回收站表，TaskStore 也从未初始化。
    bare = _make_db(tmp_path, "bare.db", with_tasks=False)
    with closing(sqlite3.connect(bare)) as conn:
        _seed_channel(conn, OLD, "old", with_tasks=False)
        conn.execute("DROP TABLE message_trash")
        plan = plan_rewrite(conn, OLD, NEW)
        assert plan["missing_tables"] == ["message_trash", "tasks"]
        assert not {"message_trash", "tasks"}.intersection(plan["rows"])
        assert plan["blocked"] is False
        result = apply_rewrite(conn, [(OLD, NEW)])
        assert result["updated"]["messages"] == 3

    assert main([*base, "--apply"]) == 0
    applied = json.loads(capsys.readouterr().out)
    assert applied["applied"] is True
    assert applied["rows"]["message_trash"] == applied["updated"]["message_trash"] == 2


def test_apply_rewrites_every_channel_scoped_table(tmp_path):
    assert list(CHANNEL_COLUMNS.items()) == CHANNEL_TABLES

    path = _make_db(tmp_path)
    with closing(sqlite3.connect(path)) as conn:
        _seed_people(conn)
        _seed_channel(conn, OLD, "old")
        before = _channel_state(conn, OLD)
        for table, _ in CHANNEL_TABLES:
            assert before[table], f"{table} 没有旧键种子行"
        assert set(before["kv"]) == set(KV_PREFIXES)
        # 种子覆盖面自检：含旧键的表恰好是通道级表 + kv
        assert _cells_containing(conn, OLD) == {t for t, _ in CHANNEL_TABLES} | {"kv"}
        people_before = {
            t: conn.execute(f"SELECT * FROM {t}").fetchall()
            for t in ("persons", "bindings", "person_profiles")
        }

        result = apply_rewrite(conn, [(OLD, NEW)])
        assert not conn.in_transaction

    # 新开连接：只看得到已提交的结果
    with closing(sqlite3.connect(path)) as conn:
        for table, column in CHANNEL_TABLES:
            # 通道键换成新键；memory_generation_attempts 的 ``:person_id`` 后缀原样保留
            expected = [
                dict(row, **{column: NEW + row[column][len(OLD):]}) for row in before[table]
            ]
            if table == "approvals":
                expected = [dict(row, platform="qqbot") for row in expected]
            if table == "channels":
                expected = [
                    dict(row, platform="qqbot", channel_type="private", channel_id="OPENID_A")
                    for row in expected
                ]
            assert _rows(conn, table, column, OLD) == [], table
            # 除通道键（及其派生列）外逐列不变：person_id 等人级列原样保留
            assert _rows(conn, table, column, NEW) == expected, table
            assert result["updated"][table] == len(before[table]), table

        assert _kv(conn, OLD) == {}
        assert _kv(conn, NEW) == before["kv"]
        assert result["updated"]["kv"] == 3
        assert set(result["updated"]) == {t for t, _ in CHANNEL_TABLES} | {"kv"}
        assert result["resolutions"] == []

        assert _cells_containing(conn, OLD) == set()
        for table, rows in people_before.items():
            assert conn.execute(f"SELECT * FROM {table}").fetchall() == rows, table
        assert ("profile", "p_owner", "fp_p", 1.0) in _attempts(conn)  # 人级去重行不动

        # 再跑一次是空操作
        again = apply_rewrite(conn, [(OLD, NEW)])
        assert set(again["updated"].values()) == {0}

    # 没有 tasks 表的库同样能改写
    bare = _make_db(tmp_path, "bare.db", with_tasks=False)
    with closing(sqlite3.connect(bare)) as conn:
        _seed_channel(conn, OLD, "old", with_tasks=False)
        result = apply_rewrite(conn, [(OLD, NEW)])
        assert "tasks" not in result["updated"]
        assert _cells_containing(conn, OLD) == set()


def test_growth_item_unique_conflict_aborts_and_rolls_back(tmp_path, monkeypatch):
    path = _make_db(tmp_path)
    with closing(sqlite3.connect(path)) as conn:
        _seed_channel(conn, OLD, "old")
        # 目标通道已有同 (person_id, subject, scope, content_key) 的条目
        conn.execute(
            "INSERT INTO growth_items(id, person_id, channel_key, content, content_key, subject,"
            " scope, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
            ("g_target", "p_owner", NEW, "喜欢安静", "喜欢安静", "other", "relation", 2.0, 2.0),
        )
        conn.commit()
    before = _snapshot(path)

    with closing(sqlite3.connect(path)) as conn:
        plan = plan_rewrite(conn, OLD, NEW)
        assert plan["blocked"] is True
        (conflict,) = plan["conflicts"]
        assert conflict["type"] == "unique_conflict"
        assert conflict["table"] == "growth_items"
        assert conflict["key"] == NEW
        assert conflict["reason"]
        assert conflict["sample"] == [{"row": "g_old", "existing": "g_target"}]

        with pytest.raises(MigrationConflict) as hit:
            apply_rewrite(conn, [(OLD, NEW)])
        assert [c["table"] for c in hit.value.conflicts] == ["growth_items"]
        assert not conn.in_transaction
    assert _snapshot(path) == before

    # 预检被绕过时，数据库唯一约束是最后一道闸：此前已写入的表必须一并回滚
    monkeypatch.setattr(migration, "plan_rewrite", lambda conn, old, new: {"conflicts": []})
    statements: list[str] = []
    with closing(sqlite3.connect(path)) as conn:
        conn.set_trace_callback(statements.append)
        with pytest.raises(MigrationConflict) as hit:
            apply_rewrite(conn, [(OLD, NEW)])
        conn.set_trace_callback(None)
        assert not conn.in_transaction
    (conflict,) = hit.value.conflicts
    assert conflict["type"] == "constraint_violation"
    assert conflict["table"] == "growth_items"
    assert any(s.startswith("UPDATE messages") for s in statements)  # 确实先写过别的表
    assert any(s.startswith("UPDATE message_trash") for s in statements)
    assert _snapshot(path) == before


def test_existing_target_kv_is_not_silently_overwritten(tmp_path):
    # ---- 值不同：记为冲突，中止，不覆盖
    path = _make_db(tmp_path, "differ.db")
    with closing(sqlite3.connect(path)) as conn:
        _seed_channel(conn, OLD, "old")
        conn.execute("INSERT INTO kv(key, value) VALUES(?, '1')", (NEW,))  # 旧键是 "0"
        conn.commit()
    before = _snapshot(path)

    with closing(sqlite3.connect(path)) as conn:
        plan = plan_rewrite(conn, OLD, NEW)
        assert plan["blocked"] is True
        (conflict,) = plan["conflicts"]
        assert (conflict["type"], conflict["table"], conflict["key"]) == ("kv_conflict", "kv", NEW)
        assert conflict["old_key"] == OLD
        assert conflict["reason"]
        assert SUMMARY_TEXT not in json.dumps(plan, ensure_ascii=False)  # 报告不带 kv 值

        with pytest.raises(MigrationConflict) as hit:
            apply_rewrite(conn, [(OLD, NEW)])
        assert [c["type"] for c in hit.value.conflicts] == ["kv_conflict"]
    assert _snapshot(path) == before

    blocked_manifest = tmp_path / "blocked.json"
    assert main(["--db", str(path), "--old", OLD, "--new", NEW, "--apply",
                 "--manifest", str(blocked_manifest)]) == 1
    recorded = json.loads(blocked_manifest.read_text(encoding="utf-8"))
    assert recorded["blocked"] is True
    assert recorded["applied"] is False
    assert [c["type"] for c in recorded["conflicts"]] == ["kv_conflict"]
    assert _snapshot(path) == before

    # ---- 值相同：视为已迁移，记 manifest（含旧值）并删掉旧键，不留孤键
    path = _make_db(tmp_path, "same.db")
    with closing(sqlite3.connect(path)) as conn:
        _seed_channel(conn, OLD, "old")
        conn.execute("INSERT INTO kv(key, value) VALUES(?, '1700000000.0')", (f"init:{NEW}",))
        conn.commit()
        kv_before = _kv(conn, OLD)

        plan = plan_rewrite(conn, OLD, NEW)
        assert plan["blocked"] is False
        assert plan["conflicts"] == []
        assert plan["rows"]["kv"] == 3
        assert [(r["type"], r["key"]) for r in plan["resolutions"]] == [
            ("kv_duplicate", f"init:{NEW}")
        ]
        assert _kv(conn, OLD) == kv_before  # plan 只读

        result = apply_rewrite(conn, [(OLD, NEW)])
        assert result["updated"]["kv"] == 3
        assert _kv(conn, NEW) == kv_before
        assert _kv(conn, OLD) == {}
        assert _cells_containing(conn, OLD) == set()

    manifest = tmp_path / "same.json"
    write_manifest(manifest, result)
    recorded = json.loads(manifest.read_text(encoding="utf-8"))
    assert recorded["generated_at"]
    assert recorded["mapping"] == [[OLD, NEW]]
    (resolution,) = recorded["resolutions"]
    assert (resolution["type"], resolution["key"]) == ("kv_duplicate", f"init:{NEW}")
    assert resolution["old_key"] == f"init:{OLD}"
    assert resolution["old_value_len"] == len("1700000000.0")
    assert "old_value" not in resolution
    assert resolution["action"]


def test_channels_row_merged_when_target_exists(tmp_path, capsys):
    for name, old_active, new_active in (("old_newer", 500.0, 300.0), ("new_newer", 200.0, 900.0)):
        path = _make_db(tmp_path, f"{name}.db")
        with closing(sqlite3.connect(path)) as conn:
            _seed_channel(conn, OLD, "old", last_active=old_active)
            conn.execute(
                "INSERT INTO channels(key, platform, channel_type, channel_id, last_active)"
                " VALUES(?,?,?,?,?)",
                (NEW, "qqbot", "private", "OPENID_A", new_active),
            )
            conn.commit()
            plan = plan_rewrite(conn, OLD, NEW)
        assert plan["blocked"] is False
        assert [r["type"] for r in plan["resolutions"]] == ["channels_merge"]

        manifest = tmp_path / f"{name}.json"
        assert main(["--db", str(path), "--map", f"{OLD}={NEW}", "--apply",
                     "--manifest", str(manifest)]) == 0
        printed = json.loads(capsys.readouterr().out)

        with closing(sqlite3.connect(path)) as conn:
            assert conn.execute(
                "SELECT key, platform, channel_type, channel_id, last_active FROM channels"
            ).fetchall() == [(NEW, "qqbot", "private", "OPENID_A", max(old_active, new_active))]

        recorded = json.loads(manifest.read_text(encoding="utf-8"))
        assert recorded["generated_at"]
        assert recorded["mode"] == "apply"
        assert recorded["applied"] is True
        assert recorded["mapping"] == [[OLD, NEW]]
        assert recorded["updated"] == printed["updated"]
        assert recorded["updated"]["channels"] == 1
        (merge,) = recorded["resolutions"]
        assert (merge["type"], merge["table"], merge["key"]) == ("channels_merge", "channels", NEW)
        assert merge["old_key"] == OLD
        assert merge["old_last_active"] == old_active
        assert merge["new_last_active"] == new_active
        assert merge["last_active"] == max(old_active, new_active)
        assert merge["action"]

    # 合并只针对 channels 行：目标通道若已有消息，两段历史不强行合并 → 中止且库保持原样
    path = _make_db(tmp_path, "dirty_target.db")
    with closing(sqlite3.connect(path)) as conn:
        _seed_channel(conn, OLD, "old")
        conn.execute(
            "INSERT INTO channels(key, platform, channel_type, channel_id, last_active)"
            " VALUES(?,?,?,?,?)",
            (NEW, "qqbot", "private", "OPENID_A", 900.0),
        )
        conn.execute(
            "INSERT INTO messages(id, channel_key, role, content, ts) VALUES(?,?,?,?,?)",
            ("m_target_test", NEW, "user", "测试", 900.0),
        )
        conn.commit()
    before = _snapshot(path)
    with closing(sqlite3.connect(path)) as conn:
        plan = plan_rewrite(conn, OLD, NEW)
        assert plan["blocked"] is True
        (conflict,) = plan["conflicts"]
        assert (conflict["type"], conflict["table"], conflict["key"]) == (
            "message_history_merge", "messages", NEW
        )
        assert (conflict["old_count"], conflict["target_count"]) == (3, 1)
        with pytest.raises(MigrationConflict):
            apply_rewrite(conn, [(OLD, NEW)])
    assert _snapshot(path) == before


def test_group_keys_are_left_untouched(tmp_path):
    untouched = {GROUP: "grp", OTHER_PLATFORM: "dc", NEAR: "near"}
    path = _make_db(tmp_path)
    with closing(sqlite3.connect(path)) as conn:
        _seed_channel(conn, OLD, "old")
        for key, tag in untouched.items():
            _seed_channel(conn, key, tag)
        before = {key: _channel_state(conn, key) for key in untouched}
        for key, state in before.items():
            assert all(state.values()), key

        plan = plan_rewrite(conn, OLD, NEW)
        assert plan["rows"]["messages"] == 3  # 只数旧私聊键自己的行
        assert plan["rows"]["memory_generation_attempts"] == 4
        apply_rewrite(conn, [(OLD, NEW)])
        assert _channel_state(conn, OLD) == {**{t: [] for t, _ in CHANNEL_TABLES}, "kv": {}}
        for key in untouched:
            assert _channel_state(conn, key) == before[key], key

    # 群通道连映射都不接受：拒绝且不写库
    snapshot = _snapshot(path)
    with closing(sqlite3.connect(path)) as conn:
        with pytest.raises(ValueError):
            plan_rewrite(conn, GROUP, "qqbot:group:GROUP_OPENID")
        with pytest.raises(ValueError):
            apply_rewrite(conn, [(GROUP, "qqbot:group:GROUP_OPENID")])
        with pytest.raises(ValueError):
            apply_rewrite(conn, [(GROUP, NEW)])
    assert main(["--db", str(path), "--old", GROUP, "--new", "qqbot:group:GROUP_OPENID",
                 "--apply"]) == 2
    assert _snapshot(path) == snapshot


def test_compaction_scope_rewritten_exactly(tmp_path):
    path = _make_db(tmp_path)
    untouched = [
        ("compaction", GROUP, "fp1", 1.0),
        ("compaction", NEAR, "fp1", 1.0),  # 仅前缀相同的另一个私聊
        ("compaction", OTHER_PLATFORM, "fp1", 1.0),
        ("compaction", OLD + "x", "fp1", 1.0),
        ("compaction", "x" + OLD, "fp1", 1.0),
        ("profile", "p_owner", "fp1", 1.0),
        ("compaction", NEW, "fp_dup", 9.0),  # 目标已有同 (kind, scope, fingerprint)
    ]
    with closing(sqlite3.connect(path)) as conn:
        _add_attempts(
            conn,
            [
                ("compaction", OLD, "fp1", 1.0),
                ("compaction", OLD, "fp2", 2.0),
                ("compaction", OLD, "fp_dup", 3.0),
                *untouched,
            ],
        )
    before = _snapshot(path)

    with closing(sqlite3.connect(path)) as conn:
        plan = plan_rewrite(conn, OLD, NEW)
        assert plan["rows"]["memory_generation_attempts"] == 3
        assert plan["target_rows"]["memory_generation_attempts"] == 1
        assert plan["blocked"] is False
        assert plan["conflicts"] == []
        (duplicate,) = plan["resolutions"]
        assert (duplicate["type"], duplicate["table"], duplicate["key"]) == (
            "duplicate_attempt", "memory_generation_attempts", NEW
        )
        assert duplicate["count"] == 1
        assert duplicate["sample"] == [
            {"kind": "compaction", "scope": OLD, "fingerprint": "fp_dup"}
        ]
        assert duplicate["action"]
    assert _snapshot(path) == before  # plan 只读

    with closing(sqlite3.connect(path)) as conn:
        result = apply_rewrite(conn, [(OLD, NEW)])
        assert result["updated"]["memory_generation_attempts"] == 3  # 改写 2 + 去重删除 1
        assert result["resolutions"] == [duplicate]
        assert _attempts(conn) == sorted(
            [("compaction", NEW, "fp1", 1.0), ("compaction", NEW, "fp2", 2.0), *untouched]
        )
        # 再跑一次是空操作
        again = apply_rewrite(conn, [(OLD, NEW)])
        assert again["updated"]["memory_generation_attempts"] == 0
        assert again["resolutions"] == []


def test_summary_scope_prefix_rewritten_and_suffix_kept(tmp_path):
    path = _make_db(tmp_path)
    untouched = [
        ("summary", f"{GROUP}:p_owner", "fp1", 1.0),
        ("summary", f"{NEAR}:p_owner", "fp1", 1.0),  # qq:private:100011:… 不是 10001 的后缀形态
        ("summary", f"{OTHER_PLATFORM}:p_owner", "fp1", 1.0),
        ("summary", f"x{OLD}:p_owner", "fp1", 1.0),
        ("profile", "p_owner", "fp1", 1.0),
        ("summary", f"{NEW}:p_dup", "fp1", 9.0),  # 目标已有同 (kind, scope, fingerprint)
        ("summary", f"{NEW}:p_dup", "fp_other", 9.0),  # 同 scope 不同指纹：不算重复
    ]
    rewritten = [
        ("summary", ":p_owner", "fp1", 1.0),
        ("summary", ":p_other", "fp1", 2.0),  # 同指纹不同人：后缀把两行分开
        ("summary", ":a:b", "fp1", 3.0),  # 后缀里带冒号也整段保留
        ("summary", ":p_dup", "fp2", 4.0),
        ("reflection", ":p_owner", "fp1", 5.0),  # 成长反思/审查的 scope 同为 通道键:person_id
        ("growth_review", ":p_owner", "fp1", 6.0),
    ]
    with closing(sqlite3.connect(path)) as conn:
        _add_attempts(
            conn,
            [
                *[(kind, OLD + suffix, fp, ts) for kind, suffix, fp, ts in rewritten],
                ("summary", f"{OLD}:p_dup", "fp1", 1.0),
                *untouched,
            ],
        )
    before = _snapshot(path)

    with closing(sqlite3.connect(path)) as conn:
        plan = plan_rewrite(conn, OLD, NEW)
        assert plan["rows"]["memory_generation_attempts"] == len(rewritten) + 1
        assert plan["blocked"] is False
        (duplicate,) = plan["resolutions"]
        assert duplicate["type"] == "duplicate_attempt"
        assert duplicate["sample"] == [
            {"kind": "summary", "scope": f"{OLD}:p_dup", "fingerprint": "fp1"}
        ]
    assert _snapshot(path) == before  # plan 只读

    with closing(sqlite3.connect(path)) as conn:
        result = apply_rewrite(conn, [(OLD, NEW)])
        assert result["updated"]["memory_generation_attempts"] == len(rewritten) + 1
        assert result["resolutions"] == [duplicate]
        assert _attempts(conn) == sorted(
            [
                *[(kind, NEW + suffix, fp, ts) for kind, suffix, fp, ts in rewritten],
                *untouched,
            ]
        )
        assert _cells_containing(conn, OLD) == {"memory_generation_attempts"}  # 仅 x{OLD}:… 那行


def test_kv_duplicate_resolution_redacts_value(tmp_path, capsys):
    path = _make_db(tmp_path)
    with closing(sqlite3.connect(path)) as conn:
        _seed_channel(conn, OLD, "old")
        summary = _kv(conn, OLD)["compacted:"]
        assert SUMMARY_TEXT in summary  # 旧值就是带可识别正文的对话摘要
        conn.execute("INSERT INTO kv(key, value) VALUES(?,?)", (f"compacted:{NEW}", summary))
        conn.commit()
    expected = {
        "type": "kv_duplicate",
        "table": "kv",
        "key": f"compacted:{NEW}",
        "old_key": f"compacted:{OLD}",
        "old_value_len": len(summary),
        "old_value_sha256_12": hashlib.sha256(summary.encode("utf-8")).hexdigest()[:12],
    }
    escaped = json.dumps(SUMMARY_TEXT)[1:-1]  # \uXXXX 转义形态也不许出现

    base = ["--db", str(path), "--old", OLD, "--new", NEW]
    for mode, name in ((["--dry-run"], "plan.json"), (["--apply"], "applied.json")):
        manifest = tmp_path / name
        assert main([*base, *mode, "--manifest", str(manifest)]) == 0
        for text in (manifest.read_text(encoding="utf-8"), capsys.readouterr().out):
            assert SUMMARY_TEXT not in text
            assert escaped not in text
            (resolution,) = json.loads(text)["resolutions"]
            assert {k: resolution[k] for k in expected} == expected
            assert "old_value" not in resolution
            assert resolution["action"]

    with closing(sqlite3.connect(path)) as conn:
        assert _kv(conn, OLD) == {}
        assert _kv(conn, NEW)["compacted:"] == summary  # 目标值原样保留
