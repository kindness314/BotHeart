"""沙箱协议导出；独立执行服务导入时不加载业务配置。"""

__all__ = ["SandboxManager", "SandboxResult"]


def __getattr__(name: str):
    if name == "SandboxManager":
        from botheart.sandbox.manager import SandboxManager
        return SandboxManager
    if name == "SandboxResult":
        from botheart.sandbox.result import SandboxResult
        return SandboxResult
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
