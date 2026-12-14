"""用户插件工坊（plugin_studio）安全边界、审批门禁与免重启热加载闭环测试。"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from botheart.config import settings
from botheart.core.db import DB
from botheart.core.tool_policy import classify_tool
from botheart.plugins.base import PluginContext
from botheart.plugins.builtin.plugin_studio import (
    plugin_install,
    plugin_studio_inspect,
    plugin_uninstall,
    validate_plugin_code,
)
from botheart.plugins.loader import PluginLoader
from botheart.schemas.message import ChannelType, ChatChannel, ChatMessage, Platform, text_segment

VALID_PLUGIN_CODE = '''"""测试书签插件。"""
from __future__ import annotations

import time
from botheart.plugins.base import BotPlugin, PluginContext
from botheart.schemas.message import ChatMessage

plugin = BotPlugin(
    name="demo_bookmarks",
    description="演示收藏插件",
    version="1.0",
    author="心",
)


@plugin.setup
async def _setup(ctx: PluginContext) -> None:
    await ctx.db.execute(
        "CREATE TABLE IF NOT EXISTS user_plugin_demo_bookmarks ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, item TEXT NOT NULL, created_at REAL NOT NULL)"
    )


@plugin.command("演示收藏", aliases=("dm",), description="添加演示收藏", permission="owner")
async def cmd_bm(ctx: PluginContext, msg: ChatMessage, args: str) -> str:
    val = args.strip()
    if not val:
        rows = await ctx.db.query("SELECT item FROM user_plugin_demo_bookmarks ORDER BY id DESC")
        return "列表：" + ",".join(r["item"] for r in rows) if rows else "暂无收藏"
    await ctx.db.execute(
        "INSERT INTO user_plugin_demo_bookmarks(item, created_at) VALUES(?, ?)",
        (val, time.time()),
    )
    return f"已收藏:{val}"
'''


def test_tool_policy_and_ast_validator_enforce_security_boundaries():
    assert classify_tool("plugin_studio", "plugin_studio_inspect", False) == "auto"
    assert classify_tool("plugin_studio", "plugin_install", True) == "human"
    assert classify_tool("plugin_studio", "plugin_uninstall", True) == "human"

    fake_loader = SimpleNamespace(_builtin_names={"notes", "plugin_studio"}, _plugins={})
    ok = validate_plugin_code("demo_bookmarks", VALID_PLUGIN_CODE, loader=fake_loader)
    assert ok["ok"] is True
    assert ok["detected"]["commands"] == ["/演示收藏"]
    assert ok["detected"]["has_setup"] is True

    # 禁止危险导入与危险调用
    for bad_snippet in (
        "import os\nfrom botheart.plugins.base import BotPlugin\nplugin = BotPlugin(name='bad_a')",
        "import subprocess\nfrom botheart.plugins.base import BotPlugin\nplugin = BotPlugin(name='bad_a')",
        "from botheart.plugins.base import BotPlugin\nplugin = BotPlugin(name='bad_a')\nx = eval('1+1')",
        "from botheart.plugins.base import BotPlugin\nplugin = BotPlugin(name='bad_a')\nf = open('/etc/passwd')",
        "from botheart.plugins.base import BotPlugin\nplugin = BotPlugin(name='bad_a')\nx = ().__class__.__subclasses__()",
    ):
        res = validate_plugin_code("bad_a", bad_snippet, loader=fake_loader)
        assert res["ok"] is False and res["errors"]

    # 禁止覆盖内置插件名与名称不一致
    assert validate_plugin_code("notes", VALID_PLUGIN_CODE.replace("demo_bookmarks", "notes"), loader=fake_loader)["ok"] is False
    assert validate_plugin_code("other_name", VALID_PLUGIN_CODE, loader=fake_loader)["ok"] is False


@pytest.mark.asyncio
async def test_plugin_studio_hot_install_execute_rollback_and_uninstall(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "owner_binding", "qq:owner-studio-1")

    db = DB(tmp_path / "botheart.db")
    await db.init()
    try:
        orch_ref = SimpleNamespace(plugins=None)

        def _ctx_builder() -> PluginContext:
            return PluginContext(bus=None, db=db, llm=None, adapters=None, memory_store=None, orchestrator=orch_ref)

        loader = PluginLoader(db, _ctx_builder)
        orch_ref.plugins = loader
        await loader.load_all()

        # 非拥有者看不到 plugin_studio 工具
        guest_tools = {t["function"]["name"] for t in loader.get_tools("qq:private:guest-1", is_owner=False)}
        owner_tools = {t["function"]["name"] for t in loader.get_tools("qq:private:owner-studio-1", is_owner=True)}
        assert "plugin_install" not in guest_tools
        assert "plugin_studio_inspect" not in guest_tools
        assert {"plugin_studio_inspect", "plugin_install", "plugin_uninstall"}.issubset(owner_tools)

        assert loader.requires_approval("plugin_studio_inspect") is False
        assert loader.requires_approval("plugin_install") is True
        assert loader.requires_approval("plugin_uninstall") is True

        owner_ch = ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="owner-studio-1")
        owner_msg = ChatMessage(
            platform=Platform.QQ, channel=owner_ch, sender_id="owner-studio-1", sender_name="主人",
            raw_text="/演示收藏 botheart", segments=[text_segment("/演示收藏 botheart")],
        )
        ctx = loader._build_ctx("plugin_studio", owner_msg)

        # 1. guide & validate 免审批可用
        guide_res = json.loads(await plugin_studio_inspect(ctx, action="guide"))
        assert guide_res["ok"] is True and "BotPlugin" in guide_res["guide"]
        val_res = json.loads(await plugin_studio_inspect(ctx, action="validate", name="demo_bookmarks", code=VALID_PLUGIN_CODE))
        assert val_res["ok"] is True

        # 2. 审批通过后执行 plugin_install：写入 data/plugins 并立即热加载生效
        inst_res = json.loads(await plugin_install(ctx, name="demo_bookmarks", summary="测试书签", code=VALID_PLUGIN_CODE))
        assert inst_res["ok"] is True, inst_res
        assert inst_res["action"] == "installed"
        assert inst_res["hot_reloaded"] is True
        assert (tmp_path / "plugins" / "demo_bookmarks.py").is_file()

        # 3. 无需重启，立即通过命令分发执行写入与查询
        handled, reply = await loader.dispatch_companion_command(owner_msg)
        assert handled is True and reply == "已收藏:botheart"

        list_msg = ChatMessage(
            platform=Platform.QQ, channel=owner_ch, sender_id="owner-studio-1", sender_name="主人",
            raw_text="/演示收藏", segments=[text_segment("/演示收藏")],
        )
        handled2, reply2 = await loader.dispatch_companion_command(list_msg)
        assert handled2 is True and "botheart" in reply2

        # 4. list 与 read 可读回已装用户插件
        ls = json.loads(await plugin_studio_inspect(ctx, action="list"))
        assert ls["count"] == 1 and ls["plugins"][0]["name"] == "demo_bookmarks" and ls["plugins"][0]["loaded"] is True
        rd = json.loads(await plugin_studio_inspect(ctx, action="read", name="demo_bookmarks"))
        assert rd["ok"] is True and "user_plugin_demo_bookmarks" in rd["code"]

        # 5. 更新失败（setup 抛异常）自动回滚旧版文件，原命令仍正常可用
        broken_code = VALID_PLUGIN_CODE.replace(
            'await ctx.db.execute(', 'raise RuntimeError("boom")\n    await ctx.db.execute(', 1
        )
        upd_fail = json.loads(await plugin_install(ctx, name="demo_bookmarks", summary="坏版本", code=broken_code))
        assert upd_fail["ok"] is False and "回滚" in upd_fail["error"]
        assert "boom" not in (tmp_path / "plugins" / "demo_bookmarks.py").read_text(encoding="utf-8")
        handled3, reply3 = await loader.dispatch_companion_command(list_msg)
        assert handled3 is True and "botheart" in reply3

        # 6. 拒绝卸载内置插件；正常卸载用户插件并移除文件
        refused = json.loads(await plugin_uninstall(ctx, name="notes"))
        assert refused["ok"] is False
        uninst = json.loads(await plugin_uninstall(ctx, name="demo_bookmarks", reason="测试清理"))
        assert uninst["ok"] is True and uninst["unloaded"] is True and uninst["removed_file"] is True
        assert not (tmp_path / "plugins" / "demo_bookmarks.py").exists()
        handled4, _ = await loader.dispatch_companion_command(list_msg)
        assert handled4 is False
    finally:
        await db.close()
