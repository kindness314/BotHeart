"""插件系统：BotPlugin 装饰器 API、PluginContext 运行期上下文、PluginLoader 加载器。"""
from botheart.plugins.base import BotPlugin, PluginContext, StopProcessing
from botheart.plugins.loader import PluginLoader

__all__ = ["BotPlugin", "PluginContext", "StopProcessing", "PluginLoader"]
