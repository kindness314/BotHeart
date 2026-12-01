"""QQ 官方机器人适配器（开放平台，WebSocket 接入）。"""
from botheart.adapters.qqbot.adapter import QQBotAdapter
from botheart.adapters.qqbot.client import QQBotClient, QQBotError
from botheart.adapters.qqbot.gateway import QQBotGateway

__all__ = ["QQBotAdapter", "QQBotClient", "QQBotError", "QQBotGateway"]
