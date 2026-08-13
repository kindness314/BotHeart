"""平台适配器。"""
from botheart.adapters.base import Adapter, AdapterRegistry
from botheart.adapters.console import ConsoleAdapter
from botheart.adapters.onebot11 import OneBot11Adapter, OneBot11Client

__all__ = ["Adapter", "AdapterRegistry", "ConsoleAdapter", "OneBot11Adapter", "OneBot11Client"]
