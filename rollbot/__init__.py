"""独立自动签到学习工具 rollbot。"""

from __future__ import annotations

__version__ = "0.1.0"

__all__ = [
    "__version__",
    "Account",
    "AccountConfigError",
    "AttendanceKind",
    "AttendanceSummary",
    "BotConfig",
    "BotStats",
    "RollBotEngine",
    "RollcallItem",
    "main",
]


def __getattr__(name: str):
    """按需延迟导出核心符号，避免导入子模块时产生额外依赖加载。"""
    if name in ("Account", "AccountConfigError"):
        from . import store

        return getattr(store, name)
    if name in ("AttendanceKind", "AttendanceSummary", "RollcallItem"):
        from . import models

        return getattr(models, name)
    if name in ("BotConfig", "BotStats", "RollBotEngine"):
        from . import engine

        return getattr(engine, name)
    if name == "main":
        from . import cli

        return cli.main
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
