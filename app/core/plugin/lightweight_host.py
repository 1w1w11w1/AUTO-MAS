"""基于 ``importlib.metadata`` entry points 与 ``pluggy`` 的极简插件宿主。

设计原则：
- 静态发现（``entry_points``）：枚举阶段不导入任何插件模块。
- 停用即零执行：命中 ``disabled_plugins`` 的插件不调用 ``ep.load()``。
- 单插件故障隔离：加载或注册异常只记入 ``errors``，不阻塞宿主与其他健康插件。
- 统一重启生效：运行期不提供换类、级联拆卸或热重载。
"""

from __future__ import annotations

import importlib.metadata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

import pluggy

from app.core.config.migrations.pipeline import DocumentPipeline

PLUGIN_ENTRY_POINT_GROUP = "automas.plugins"

hookspec = pluggy.HookspecMarker("automas")
hookimpl = pluggy.HookimplMarker("automas")


class AutoMasHookSpec:
    """宿主对外暴露的最小插件钩子契约。"""

    @hookspec
    def register_migrations(self) -> Mapping[str, DocumentPipeline]:
        """返回 ``{type_name: DocumentPipeline}``，用于按类型接力迁移本插件私有数据。"""
        raise NotImplementedError

    @hookspec
    def register_pages(self) -> list[dict[str, Any]]:
        """返回声明式前端挂载页描述（路由、标题、入口）。"""
        raise NotImplementedError

    @hookspec
    def register_adapters(self) -> Mapping[str, Any]:
        """返回本插件提供的适配器构造器。"""
        raise NotImplementedError


@dataclass(frozen=True)
class PluginLoadReport:
    """一次启动加载的完整结果摘要（只读）。"""

    loaded: tuple[str, ...]
    skipped_disabled: tuple[str, ...]
    errors: dict[str, str] = field(default_factory=dict)
    migrations: dict[str, DocumentPipeline] = field(default_factory=dict)
    pages: tuple[dict[str, Any], ...] = ()
    adapters: dict[str, Any] = field(default_factory=dict)


def _discover_entry_points(group: str) -> list[importlib.metadata.EntryPoint]:
    return list(importlib.metadata.entry_points(group=group))


def load_plugins(
    *,
    disabled: set[str] | None = None,
    group: str = PLUGIN_ENTRY_POINT_GROUP,
    entry_points: Iterable[Any] | None = None,
) -> tuple[pluggy.PluginManager, PluginLoadReport]:
    """按静态 entry points 加载已启用插件，返回 ``(PluginManager, PluginLoadReport)``。

    ``entry_points`` 参数支持测试注入假对象（只需具备 ``.name`` 与 ``.load()``）。
    """
    disabled_set = disabled or set()
    pm = pluggy.PluginManager("automas")
    pm.add_hookspecs(AutoMasHookSpec)

    loaded: list[str] = []
    skipped: list[str] = []
    errors: dict[str, str] = {}
    migrations: dict[str, DocumentPipeline] = {}
    pages: list[dict[str, Any]] = []
    adapters: dict[str, Any] = {}

    candidates = (
        list(entry_points)
        if entry_points is not None
        else _discover_entry_points(group)
    )

    for ep in candidates:
        name = str(ep.name)
        if name in disabled_set:
            skipped.append(name)
            continue
        try:
            obj = ep.load()
            plugin = obj() if callable(obj) else obj
            pm.register(plugin, name=name)
            loaded.append(name)
        except Exception as exc:  # noqa: BLE001
            errors[name] = f"{type(exc).__name__}: {exc}"
            continue

    # 收集钩子贡献时同样逐插件隔离异常。
    for name in list(loaded):
        plugin = pm.get_plugin(name)
        if plugin is None:
            continue
        try:
            if hasattr(plugin, "register_migrations"):
                contrib = plugin.register_migrations() or {}
                for type_name, pipe in contrib.items():
                    if isinstance(pipe, DocumentPipeline):
                        migrations[str(type_name)] = pipe
            if hasattr(plugin, "register_pages"):
                for page in plugin.register_pages() or []:
                    pages.append({"plugin": name, **dict(page)})
            if hasattr(plugin, "register_adapters"):
                for adapter_name, adapter in (plugin.register_adapters() or {}).items():
                    adapters[str(adapter_name)] = adapter
        except Exception as exc:  # noqa: BLE001
            pm.unregister(name=name)
            loaded.remove(name)
            errors[name] = f"{type(exc).__name__}: {exc}"

    return pm, PluginLoadReport(
        loaded=tuple(loaded),
        skipped_disabled=tuple(skipped),
        errors=errors,
        migrations=migrations,
        pages=tuple(pages),
        adapters=adapters,
    )
