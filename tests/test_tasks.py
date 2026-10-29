"""任务板：编号归一化、认领并发、状态权限、Markdown 导入导出。"""
from pathlib import Path

import pytest

from botheart.adapters.base import Adapter, AdapterRegistry
from botheart.core.bus import EventBus
from botheart.core.llm import LLMClient
from botheart.memory import MemoryStore, VectorStore
from botheart.plugins import PluginContext, PluginLoader
from botheart.schemas.message import (
    ChannelType,
    ChatChannel,
    ChatMessage,
    OutgoingMessage,
    Platform,
    PlatformProfile,
    extract_text,
    text_segment,
)
from botheart.tasks import (
    STATUS_CLAIMED,
    STATUS_DONE,
    STATUS_IN_PROGRESS,
    STATUS_TODO,
    TaskStore,
    normalize_task_id,
    parse_import_markdown,
    render_board,
)


@pytest.fixture
async def store(db, tmp_path):
    s = TaskStore(db, tmp_path / "tasks" / "BOARD.md")
    await s.init()
    return s


class CaptureAdapter(Adapter):
    platform = Platform.CONSOLE

    def __init__(self, bus):
        super().__init__(bus)
        self.sent: list[str] = []
        self.files: list[tuple[str, str]] = []

    async def start(self):
        pass

    async def stop(self):
        pass

    async def send(self, channel, segments):
        self.sent.append(extract_text(segments))
        return OutgoingMessage(channel=channel, segments=segments)

    async def send_file(self, channel, name, b64):
        self.files.append((name, b64))
        return True

    async def get_profile(self):
        return PlatformProfile(platform=Platform.CONSOLE, connected=True)


def make_msg(text: str, sender: str = "u1", name: str = "Alice") -> ChatMessage:
    return ChatMessage(
        platform=Platform.CONSOLE,
        channel=ChatChannel(
            platform=Platform.CONSOLE, channel_type=ChannelType.PRIVATE, channel_id="console"
        ),
        sender_id=sender,
        sender_name=name,
        segments=[text_segment(text)],
        raw_text=text,
    )


async def make_task_loader(db, store, tmp_path):
    bus = EventBus()
    adapters = AdapterRegistry()
    cap = CaptureAdapter(bus)
    adapters.register(cap)
    memory = MemoryStore(db, VectorStore("t", "http://127.0.0.1:1", lambda texts: None))

    async def person_id_of(msg: ChatMessage) -> str:
        return f"person:{msg.sender_id}"

    async def is_owner(msg: ChatMessage) -> bool:
        return msg.sender_id == "owner"

    def ctx_builder():
        ctx = PluginContext(
            bus=bus,
            db=db,
            llm=LLMClient("", "", mock=True),
            adapters=adapters,
            memory_store=memory,
            tasks=store,
        )
        ctx.person_id_of = person_id_of
        ctx.is_owner_fn = is_owner
        return ctx

    loader = PluginLoader(db, ctx_builder)
    await loader.load_all()
    return loader, cap


def test_normalize_task_id():
    assert normalize_task_id("1") == "T-0001"
    assert normalize_task_id("t-12") == "T-0012"
    assert normalize_task_id("T-0007") == "T-0007"
    assert normalize_task_id("abc") == ""
    assert normalize_task_id("") == ""


async def test_create_claim_and_duplicate(store):
    task = await store.create("修复登录", created_by="p-a", created_by_name="Alice")
    assert task["id"] == "T-0001"
    assert task["status"] == STATUS_TODO
    assert task["tags"] == []

    ok, msg = await store.claim(task["id"], "p-b", "Bob")
    assert ok, msg
    current = await store.get(task["id"])
    assert current["status"] == STATUS_CLAIMED
    assert current["assignee_person_id"] == "p-b"

    ok, msg = await store.claim(task["id"], "p-c", "Carol")
    assert not ok
    assert "Bob" in msg

    ok, msg = await store.claim(task["id"], "p-b", "Bob")
    assert ok


async def test_status_permissions_and_transitions(store):
    task = await store.create("部署", assignee="person:p-a")
    await store.claim(task["id"], "p-a", "Alice")

    ok, msg = await store.update_status(task["id"], STATUS_IN_PROGRESS, "p-b", "Bob")
    assert not ok
    assert "认领人" in msg

    ok, msg = await store.update_status(task["id"], STATUS_IN_PROGRESS, "p-a", "Alice")
    assert ok, msg

    ok, msg = await store.update_status(task["id"], STATUS_DONE, "p-a", "Alice")
    assert ok, msg
    done = await store.get(task["id"])
    assert done["status"] == STATUS_DONE
    assert done["completed_at"] > 0

    ok, msg = await store.update_status(task["id"], "cancelled", "p-a", "Alice")
    assert not ok
    assert "主人" in msg

    ok, msg = await store.update_status(
        task["id"], "cancelled", "owner", "Owner", is_owner=True
    )
    assert ok, msg

    ok, msg = await store.update_status(
        task["id"], STATUS_TODO, "owner", "Owner", is_owner=True
    )
    assert ok, msg
    reopened = await store.get(task["id"])
    assert reopened["status"] == STATUS_TODO
    assert reopened["assignee_person_id"] == ""


async def test_claim_rejects_assigned_task(store):
    task = await store.create("指派任务", assignee="person:p-a")
    assert task["status"] == STATUS_CLAIMED
    ok, msg = await store.claim(task["id"], "p-b", "Bob")
    assert not ok
    assert "已经" in msg or "认领" in msg


async def test_import_markdown_creates_and_updates(store):
    text = """# 任务上传

## T-0001 修复登录问题
- 状态: 待认领
- 优先级: 高
- 截止: 2026-11-01
- 标签: 后端, 安全
- 链接: https://github.com/owner/repo/issues/1
- 描述: 补充复现步骤

## 另一个任务
- 优先级: 低
- 认领人: qq:123456
"""
    result = await store.import_markdown(text, "web", "面板主人")
    assert not result["errors"], result["errors"]
    assert result["created"] == ["T-0001", "T-0002"]

    first = await store.get("T-0001")
    assert first["priority"] == "high"
    assert first["tags"] == ["后端", "安全"]
    assert first["due_at"] > 0

    update = """## T-0001 修复登录问题（已更新）
- 状态: 进行中
- 优先级: 低
- 认领人: person:p-abc
"""
    result = await store.import_markdown(update, "web", "面板主人")
    assert not result["errors"], result["errors"]
    assert result["updated"] == ["T-0001"]
    first = await store.get("T-0001")
    assert first["title"] == "修复登录问题（已更新）"
    assert first["status"] == STATUS_IN_PROGRESS
    assert first["priority"] == "low"
    assert first["assignee_person_id"] == "p-abc"


async def test_import_errors_are_reported(store):
    drafts, errors = parse_import_markdown("## 只有标题\n- 截止: 不是日期\n")
    assert drafts and not errors
    result = await store.import_markdown("## 只有标题\n- 截止: 不是日期\n")
    assert result["errors"], "非法截止时间应报错"


async def test_board_rendering_and_file(store):
    task = await store.create(
        "写文档",
        description="README 增加任务板说明",
        priority="high",
        tags=["docs"],
        due_at=1893456000,
        external_url="https://example.com/x",
    )
    await store.claim(task["id"], "p-a", "Alice")
    path = await store.write_board()
    assert path is not None
    text = Path(path).read_text(encoding="utf-8")
    assert "任务板" in text
    assert task["id"] in text
    assert "待认领" in text
    assert "进行中" in text
    assert "- [ ]" in text
    assert "docs" in text
    assert "example.com" in text

    rendered = render_board(await store.list_tasks(limit=100))
    assert "## 概览" in rendered


async def test_plugin_commands_end_to_end(db, store, tmp_path):
    loader, cap = await make_task_loader(db, store, tmp_path)
    assert await loader.dispatch_message(make_msg("/任务 添加 修复登录", "u1", "Alice"))
    assert "T-0001" in cap.sent[-1]

    assert await loader.dispatch_message(make_msg("/认领 T-0001", "u2", "Bob"))
    task = await store.get("T-0001")
    assert task["assignee_name"] == "Bob"
    assert task["status"] == STATUS_CLAIMED

    assert await loader.dispatch_message(make_msg("/完成 T-0001 已修复", "u2", "Bob"))
    task = await store.get("T-0001")
    assert task["status"] == STATUS_DONE

    ok, _ = await store.update_status("T-0001", "cancelled", "owner", "Owner", is_owner=True)
    assert ok
    assert await loader.dispatch_message(make_msg("/任务 已取消", "u1", "Alice"))
    assert "T-0001" in cap.sent[-1]

    assert await loader.dispatch_message(make_msg("/任务板", "owner", "Owner"))
    assert (tmp_path / "tasks" / "BOARD.md").exists()


@pytest.mark.parametrize("assignee", ["me", "我", "Alice"])
async def test_tool_self_assignment_uses_bound_person(db, store, tmp_path, assignee):
    await db.execute(
        "INSERT INTO persons(id, name, created_at, last_active_at) VALUES(?,?,?,?)",
        ("p_alice", "Alice", 1, 1),
    )
    await db.execute(
        "INSERT INTO bindings(platform, external_id, person_id, name, is_owner) VALUES(?,?,?,?,0)",
        ("console", "u1", "p_alice", "Alice"),
    )
    loader, cap = await make_task_loader(db, store, tmp_path)
    import json

    result = await loader.invoke_tool(
        "task_create",
        json.dumps({"title": "自己负责的任务", "assignee": assignee}),
        make_msg("登记给我", "u1", "Alice"),
    )
    assert "已登记" in result
    task = await store.get("T-0001")
    assert task["assignee_person_id"] == "p_alice"
    assert task["assignee_name"] == "Alice"
    mine = await loader.invoke_tool("task_list", '{"mine": true}', make_msg("我的任务"))
    assert "自己负责的任务" in mine
    assert await loader.dispatch_message(make_msg("/完成 T-0001", "u1", "Alice"))
    assert "已完成" in cap.sent[-1]
    assert (await store.get("T-0001"))["status"] == STATUS_DONE
    assert "已完成" in store.board_path.read_text(encoding="utf-8")


async def test_assign_by_person_id_then_complete_command(db, store, tmp_path):
    await db.execute(
        "INSERT INTO persons(id, name, created_at, last_active_at) VALUES(?,?,?,?)",
        ("p_bob", "Bob", 1, 1),
    )
    await db.execute(
        "INSERT INTO bindings(platform, external_id, person_id, name, is_owner) VALUES(?,?,?,?,0)",
        ("console", "u2", "p_bob", "Bob"),
    )
    task = await store.create("按人物编号指派")
    ok, result = await store.assign(task["id"], "p_bob", "owner", "Owner")
    assert ok, result
    assert (await store.get(task["id"]))["assignee_person_id"] == "p_bob"
    loader, cap = await make_task_loader(db, store, tmp_path)
    assert await loader.dispatch_message(make_msg("/完成 T-0001", "u2", "Bob"))
    assert "已完成" in cap.sent[-1]
    assert (await store.get(task["id"]))["status"] == STATUS_DONE


def test_web_api_task_lifecycle(store, tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from botheart.web.api import create_api_router

    class FakeSettings:
        admin_token = "testtoken"
        data_dir = str(tmp_path)

    class FakeDeps:
        db = store.db
        settings = FakeSettings()
        tasks = store

    app = FastAPI()
    app.include_router(create_api_router(FakeDeps()))
    c = TestClient(app)
    assert c.get("/api/tasks").status_code == 401

    c.headers["Authorization"] = "Bearer testtoken"
    r = c.post("/api/tasks", json={"title": "面板建任务", "priority": "high", "due": "2026-11-01"})
    assert r.status_code == 200, r.text
    assert r.json()["task"]["id"] == "T-0001"

    r = c.get("/api/tasks")
    assert r.status_code == 200
    assert r.json()["stats"]["total"] == 1

    r = c.patch("/api/tasks/T-0001", json={"status": "in_progress"})
    assert r.status_code == 200, r.text
    assert r.json()["task"]["status"] == STATUS_IN_PROGRESS

    r = c.patch("/api/tasks/T-0001", json={"status": ""})
    assert r.status_code == 400

    r = c.patch(
        "/api/tasks/T-0001",
        json={
            "title": "面板改任务",
            "description": "面板编辑描述",
            "priority": "low",
            "status": STATUS_IN_PROGRESS,
            "assignee": "qq:88888",
            "due": "2027-01-15",
            "tags": ["web", "edit"],
            "external_url": "https://example.com/task",
        },
    )
    assert r.status_code == 200, r.text
    task = r.json()["task"]
    assert task["title"] == "面板改任务"
    assert task["description"] == "面板编辑描述"
    assert task["priority"] == "low"
    assert task["status"] == STATUS_IN_PROGRESS
    assert task["assignee_person_id"] == "qq:88888"
    assert task["assignee_name"] == "qq:88888"
    assert task["due_at"] > 0
    assert task["tags"] == ["web", "edit"]
    assert task["external_url"] == "https://example.com/task"

    r = c.get("/api/tasks/board.md")
    assert r.status_code == 200
    assert "面板改任务" in r.text

    r = c.post(
        "/api/tasks/import",
        json={"markdown": "## T-0002 导入任务\n- 优先级: 低\n"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["created"] == ["T-0002"]

    # 非法状态要在写入其他字段之前被拒绝，不能留下半更新。
    r = c.patch("/api/tasks/T-0002", json={"title": "不应保存", "status": "bogus"})
    assert r.status_code == 400
    r = c.patch("/api/tasks/T-0002", json={"title": "不应保存", "status": "claimed"})
    assert r.status_code == 400
    imported = next(t for t in c.get("/api/tasks").json()["tasks"] if t["id"] == "T-0002")
    assert imported["title"] == "导入任务"
    assert imported["status"] == STATUS_TODO

    r = c.delete("/api/tasks/T-0001")
    assert r.status_code == 200
    assert c.get("/api/tasks").json()["stats"]["total"] == 1
    c.close()
