"""分层审批策略与自然语言插件命令桥接（plugin_bridge）安全及功能测试。"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from botheart.config import settings
from botheart.core.db import DB
from botheart.core.tool_policy import classify_tool
from botheart.plugins.base import PluginContext
from botheart.plugins.builtin.plugin_bridge import plugin_commands_catalog, run_plugin_command
from botheart.plugins.builtin.plugin_studio import plugin_install
from botheart.plugins.loader import PluginLoader
from botheart.schemas.message import ChannelType, ChatChannel, ChatMessage, Platform, text_segment

USER_BOOKMARK_PLUGIN = '''from __future__ import annotations

import time
from botheart.plugins.base import BotPlugin, PluginContext
from botheart.schemas.message import ChatMessage

plugin = BotPlugin(name="mini_bm", description="测试收藏", version="1.0", author="心")


@plugin.setup
async def _setup(ctx: PluginContext) -> None:
    await ctx.db.execute(
        "CREATE TABLE IF NOT EXISTS user_plugin_mini_bm (id INTEGER PRIMARY KEY AUTOINCREMENT, item TEXT NOT NULL)"
    )


@plugin.command("小收藏", aliases=("mbm",), description="新增或列出测试收藏", permission="owner")
async def cmd_bm(ctx: PluginContext, msg: ChatMessage, args: str) -> str:
    val = args.strip()
    if not val:
        rows = await ctx.db.query("SELECT id, item FROM user_plugin_mini_bm ORDER BY id DESC")
        return ",".join(f"#{r['id']}:{r['item']}" for r in rows) if rows else "空的"
    rid = await ctx.db.execute("INSERT INTO user_plugin_mini_bm(item) VALUES(?)", (val,))
    return f"已存#{rid}:{val}"


@plugin.tool(
    "mini_bm_save",
    description="非敏感写入工具",
    parameters={"type": "object", "properties": {"item": {"type": "string"}}, "required": ["item"]},
    sensitive=False,
)
async def tool_save(ctx: PluginContext, item: str) -> str:
    rid = await ctx.db.execute("INSERT INTO user_plugin_mini_bm(item) VALUES(?)", (item,))
    return f"ok:{rid}"


@plugin.tool(
    "mini_bm_purge",
    description="显式高危清空工具",
    parameters={"type": "object", "properties": {}},
    sensitive=True,
)
async def tool_purge(ctx: PluginContext) -> str:
    await ctx.db.execute("DELETE FROM user_plugin_mini_bm")
    return "purged"
'''


def test_tiered_builtin_approval_policy():
    # 日常只读/本人生活工具免审批
    assert classify_tool("agentmeter", "agentmeter_status", False) == "auto"
    assert classify_tool("agentmeter", "agentmeter_set_alerts", False) == "auto"
    assert classify_tool("life_plan", "life_daily_brief", False) == "auto"
    assert classify_tool("workbench", "care_thread", False) == "auto"
    assert classify_tool("ysu", "ysu_campus_info", False) == "auto"
    assert classify_tool("ysu", "ysu_empty_rooms", False) == "auto"
    assert classify_tool("github_watch", "github_to_task", False) == "auto"
    assert classify_tool("plugin_bridge", "plugin_commands_catalog", False) == "auto"
    assert classify_tool("plugin_bridge", "run_plugin_command", False) == "auto"

    # 真正高危操作继续铁律锁死审批
    assert classify_tool("plugin_studio", "plugin_install", True) == "human"
    assert classify_tool("plugin_studio", "plugin_uninstall", True) == "human"
    assert classify_tool("github_invite", "github_join_team", False) == "human"


@pytest.mark.asyncio
async def test_user_plugin_approval_tiering_and_command_bridge(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "owner_binding", "qq:owner-bridge-1")

    db = DB(tmp_path / "botheart.db")
    await db.init()
    try:
        orch_ref = SimpleNamespace(plugins=None)

        def _ctx_builder() -> PluginContext:
            return PluginContext(bus=None, db=db, llm=None, adapters=None, memory_store=None, orchestrator=orch_ref)

        loader = PluginLoader(db, _ctx_builder)
        orch_ref.plugins = loader
        await loader.load_all()

        owner_ch = ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="owner-bridge-1")
        owner_msg = ChatMessage(
            platform=Platform.QQ, channel=owner_ch, sender_id="owner-bridge-1", sender_name="主人",
            raw_text="帮我收藏一下", segments=[text_segment("帮我收藏一下")],
        )
        guest_ch = ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="guest-99")
        guest_msg = ChatMessage(
            platform=Platform.QQ, channel=guest_ch, sender_id="guest-99", sender_name="访客",
            raw_text="查看", segments=[text_segment("查看")],
        )

        # 1. 热安装用户插件 mini_bm
        studio_ctx = loader._build_ctx("plugin_studio", owner_msg)
        res = json.loads(await plugin_install(studio_ctx, name="mini_bm", summary="测试", code=USER_BOOKMARK_PLUGIN))
        assert res["ok"] is True, res

        # 2. 用户插件分层审批：
        #    - 拥有者私聊 + 非敏感 tool -> 免重复审批 (False)
        #    - 非拥有者/群聊 + 非敏感 tool -> 仍需审批 (True)
        #    - 显式 sensitive=True tool -> 即使拥有者私聊也必须审批 (True)
        assert loader.requires_approval("mini_bm_save", is_owner_private=True) is False
        assert loader.requires_approval("mini_bm_save", is_owner_private=False) is True
        assert loader.requires_approval("mini_bm_purge", is_owner_private=True) is True

        # 3. plugin_commands_catalog 发现新装命令，且自动隐藏高危管理命令（允许/配对手机/加入开发部）
        bridge_ctx = loader._build_ctx("plugin_bridge", owner_msg)
        cat_all = json.loads(await plugin_commands_catalog(bridge_ctx, query=""))
        assert cat_all["ok"] is True
        cmd_names = {c["command"] for c in cat_all["commands"]}
        assert "小收藏" in cmd_names
        assert "允许" not in cmd_names
        assert "配对手机" not in cmd_names
        assert "加入开发部" not in cmd_names

        cat_filtered = json.loads(await plugin_commands_catalog(bridge_ctx, query="收藏"))
        assert any(c["command"] == "小收藏" for c in cat_filtered["commands"])

        # 4. run_plugin_command 直接代劳用户插件命令并捕获返回值
        r1 = json.loads(await run_plugin_command(bridge_ctx, command="小收藏", args="botheart-v2"))
        assert r1["ok"] is True and "已存#1:botheart-v2" in r1["output"]
        r2 = json.loads(await run_plugin_command(bridge_ctx, command="/mbm", args=""))
        assert r2["ok"] is True and "#1:botheart-v2" in r2["output"]

        # 5. 安全黑名单：严禁模型通过 run_plugin_command 自批或越权配对/拉人
        for blocked in ("允许", "approve", "拒绝", "配对手机", "加入开发部"):
            blk = json.loads(await run_plugin_command(bridge_ctx, command=blocked, args="ap_1234567890"))
            assert blk["ok"] is False and "安全限制" in blk["error"]

        # 6. 非拥有者不能通过 bridge 执行 owner 命令
        guest_ctx = loader._build_ctx("plugin_bridge", guest_msg)
        denied = json.loads(await run_plugin_command(guest_ctx, command="小收藏", args="hack"))
        assert denied["ok"] is False and "拥有者" in denied["output"]
    finally:
        await db.close()
