"""宿主负责的扩展类型登记、锁检查与回滚。"""

from __future__ import annotations

import weakref
from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from app.config import (
    ConfigCollection,
    ConfigEntry,
    ConfigNode,
    NodeState,
    config_manager,
)
from app.models.config import ToolEntry
from app.plugin.types import LifecycleContext, PluginState

if TYPE_CHECKING:
    from app.models.config import PluginRecord
    from app.plugin.base.game import GameAdapterPlugin
    from app.plugin.base.script import ScriptAdapterPlugin
    from app.plugin.base.tool import ToolPlugin


def _locked_subtree(node: ConfigNode) -> bool:
    return node.is_locked or any(
        _locked_subtree(child) for child in node.iter_children()
    )


async def _register_type[T: ConfigNode](
    collection: ConfigCollection[T], cls: type[T]
) -> bool:
    """返回是否新增登记。"""
    if collection.activation_state == NodeState.INACTIVE:
        collection.register_initial_type(cls)
        return True

    current = collection.entry_types.get(cls.__name__)
    if current is None:
        collection.add_type(cls)
    elif current is cls:
        return False
    else:
        raise ValueError(f"Entry 类型名冲突: {cls.__name__!r} 已由其他类型占用")
    await collection.commit()
    return True


async def _remove_type[T: ConfigNode](
    collection: ConfigCollection[T], entry_cls: type[T]
) -> None:
    if collection.entry_types.get(entry_cls.__name__) is not entry_cls:
        return
    if collection.activation_state == NodeState.INACTIVE:
        collection.remove_initial_type(entry_cls)
    else:
        collection.remove_type(entry_cls)
        await collection.commit()


class _ExtensionRuntime:
    def __init__(
        self, plugin: GameAdapterPlugin | ScriptAdapterPlugin | ToolPlugin
    ) -> None:
        """保存插件名称及注册记录的弱引用，让宿主适配接线不延长插件实例的存活时间。"""
        self._record_ref = weakref.ref(plugin.record)
        self.plugin_name = plugin.plugin_name

    @property
    def record(self) -> PluginRecord:
        """取得仍存活的插件注册记录，记录已回收时明确报告接线失效。"""
        record = self._record_ref()
        if record is None:
            raise RuntimeError("插件注册表项已回收")
        return record

    @property
    def lifecycle_context(self) -> LifecycleContext:
        """将记录中的生命周期上下文转换为枚举，供注册与恢复流程选择对应语义。"""
        return LifecycleContext(self.record.info.lifecycle_context)


class GameAdapterRuntime(_ExtensionRuntime):
    def __init__(self, plugin: GameAdapterPlugin) -> None:
        """绑定游戏、设备和控制器声明，并初始化宿主注册失败时使用的回滚标记。"""
        super().__init__(plugin)
        self.decl = plugin.decl
        self.game_class = plugin.game_class
        self.device_class = plugin.device_class
        self.control_class = plugin.control_class
        self._game_type_added = False

    def instances(self) -> Iterable[ConfigNode]:
        """从宿主游戏配置集合中筛选属于当前游戏插件的实例，供生命周期处理。"""
        from app.core import Config

        return tuple(
            entry
            for entry in Config.GameConfig.values()
            if isinstance(entry, self.game_class)
        )

    def precheck_locks(self) -> None:
        """用本类创建的游戏配置若已锁定，则无法停用或重载。"""
        from app.core import Config
        from app.plugin.errors import PluginPrecheckError

        game_class = self.game_class
        for entry in Config.GameConfig.values():
            if not isinstance(entry, game_class) or not _locked_subtree(entry):
                continue
            raise PluginPrecheckError(
                f"用 {game_class.__name__} 创建的游戏配置 {entry.uid} 已锁定，"
                f"无法禁用/重载/卸载",
                payload={
                    "plugin": self.plugin_name,
                    "game_uid": str(entry.uid),
                    "script_type": game_class.__name__,
                },
            )

    async def system_enable(self) -> None:
        """登记游戏配置类与控制器；失败时按 ``_game_type_added`` 对称回退。"""
        from app.core import Config
        from app.core.game_manager import GameManager
        from app.core.plugin import Plugin

        game_class = self.game_class
        device_class = self.device_class
        control_class = self.control_class

        self._game_type_added = await _register_type(Config.GameConfig, game_class)
        if Config.GameConfig.activation_state == NodeState.ACTIVE:
            for entry in list(Config.GameConfig.values()):
                if not isinstance(entry, game_class):
                    continue
                if device_class.__name__ not in entry.devices.entry_types:
                    entry.devices.add_type(device_class)
                    await entry.devices.commit()
                existing_control = entry._game_control
                if existing_control is None:
                    existing_control = GameManager.create_control(
                        config=entry, control_class=control_class
                    )
                    from app.models.config.game import game_control_created

                    await game_control_created.send_async(
                        entry, control=existing_control
                    )

        assert self.decl is not None
        Plugin.game_types[self.record.uid] = self.decl

    async def system_disable(self) -> None:
        """禁用清理：类型表 → 目录 → 清标记。"""
        from app.core import Config
        from app.core.plugin import Plugin

        await _remove_type(Config.GameConfig, self.game_class)
        Plugin.game_types.pop(self.record.uid, None)
        self._game_type_added = False

    async def system_rollback(
        self,
        during: PluginState,
        lifecycle_context: LifecycleContext,
        exc: BaseException,
    ) -> None:
        """按本次登记结果对称回退。"""
        _ = (lifecycle_context, exc)
        from app.core import Config
        from app.core.plugin import Plugin

        if during == PluginState.ENABLING:
            if self._game_type_added:
                await _remove_type(Config.GameConfig, self.game_class)
                self._game_type_added = False
            if Plugin.game_types.get(self.record.uid) is self.decl:
                Plugin.game_types.pop(self.record.uid, None)
            return

        if during in {PluginState.DISABLING, PluginState.UNLOADING}:
            await self.system_disable()


class ScriptAdapterRuntime(_ExtensionRuntime):
    def __init__(self, plugin: ScriptAdapterPlugin) -> None:
        """绑定脚本、用户和计划声明，初始化脚本配置注册的回滚标记。"""
        super().__init__(plugin)
        self.decl = plugin.decl
        self.script_type = plugin.script_type
        self.plan_type = plugin.plan_type
        self._script_type_added = False
        self._plan_type_added = False

    def instances(self) -> Iterable[ConfigNode]:
        """从宿主脚本配置集合中筛选属于当前专项插件的实例，供卸载、重载等流程处理。"""
        from app.core import Config

        return tuple(
            entry
            for entry in Config.ScriptConfig.values()
            if type(entry) is self.script_type
        )

    def precheck_locks(self) -> None:
        """托管、账号或计划仍被任务占用时，整次拆卸在预检阶段拒绝。"""
        from app.core import Config
        from app.plugin.errors import PluginPrecheckError

        for collection, cls, label, key in (
            (Config.ScriptConfig, self.script_type, "脚本", "script_uid"),
            (Config.PlanConfig, self.plan_type, "计划表", "plan_uid"),
        ):
            if cls is None:
                continue
            for entry in collection.values():
                if type(entry) is cls and _locked_subtree(entry):
                    raise PluginPrecheckError(
                        f"{label}配置 {entry.uid} 已锁定，无法禁用/重载/卸载",
                        payload={"plugin": self.plugin_name, key: str(entry.uid)},
                    )

    async def system_enable(self) -> None:
        """登记脚本类型、计划类型与类型目录。"""
        from app.core import Config
        from app.core.plugin import Plugin

        script_type = self.script_type
        script_type.bind_runtime_signals()
        # [兼容旧专项] 根集合仍以旧专项联合类型公开；这里仅操作动态类型表。
        scripts = cast(ConfigCollection[ConfigEntry], Config.ScriptConfig)
        plans = cast(ConfigCollection[ConfigEntry], Config.PlanConfig)

        self._script_type_added = await _register_type(scripts, script_type)
        if self.plan_type is not None:
            self._plan_type_added = await _register_type(plans, self.plan_type)

        assert self.decl is not None
        Plugin.script_types[self.record.uid] = self.decl

    async def system_disable(self) -> None:
        """禁用清理：类型表 → 目录 → 清标记。"""
        from app.core import Config
        from app.core.plugin import Plugin

        script_type = self.script_type
        script_type.bind_runtime_signals()
        scripts = cast(ConfigCollection[ConfigEntry], Config.ScriptConfig)
        plans = cast(ConfigCollection[ConfigEntry], Config.PlanConfig)
        async with config_manager.transaction():
            await _remove_type(scripts, script_type)
            if self.plan_type is not None:
                await _remove_type(plans, self.plan_type)
        Plugin.script_types.pop(self.record.uid, None)
        self._script_type_added = False
        self._plan_type_added = False

    async def system_rollback(
        self,
        during: PluginState,
        lifecycle_context: LifecycleContext,
        exc: BaseException,
    ) -> None:
        """按本次登记结果对称回退。"""
        _ = (lifecycle_context, exc)
        from app.core import Config
        from app.core.plugin import Plugin

        script_type = self.script_type
        script_type.bind_runtime_signals()
        scripts = cast(ConfigCollection[ConfigEntry], Config.ScriptConfig)
        plans = cast(ConfigCollection[ConfigEntry], Config.PlanConfig)

        if during == PluginState.ENABLING:
            async with config_manager.transaction():
                if self._script_type_added:
                    await _remove_type(scripts, script_type)
                    self._script_type_added = False
                if self.plan_type is not None and self._plan_type_added:
                    await _remove_type(plans, self.plan_type)
                    self._plan_type_added = False
            if Plugin.script_types.get(self.record.uid) is self.decl:
                Plugin.script_types.pop(self.record.uid, None)
            return

        if during in {PluginState.DISABLING, PluginState.UNLOADING}:
            await self.system_disable()


@dataclass(frozen=True)
class ToolRegistration:
    key: str
    tool_class: type[ToolEntry]


async def ensure_tool_entry(
    tools: ConfigCollection[ToolEntry], cls: type[ToolEntry]
) -> None:
    """冷启动恢复和热启用共用单实例约束。"""
    entries = [entry for entry in tools.values() if type(entry) is cls]
    if len(entries) > 1:
        raise ValueError(f"工具配置重复：{cls.__name__}")
    if not entries and not tools.has_unavailable_type(cls.__name__):
        tools.add(cls)
        await tools.commit()


class ToolPluginRuntime(_ExtensionRuntime):
    def __init__(self, plugin: ToolPlugin) -> None:
        super().__init__(plugin)
        cls = plugin.decl.tool_class
        key = plugin.tool_type_key
        # 仅提供自定义页面的插件也能直接声明 ToolEntry，按类型键隔离存储身份。
        if cls is ToolEntry:
            cls = type(f"ToolEntry_{key}", (ToolEntry,), {})
        self.tool = ToolRegistration(key, cls)
        self._tool_type_added = False

    def instances(self) -> Iterable[ConfigNode]:
        from app.core import Config

        return tuple(
            item
            for item in Config.ToolConfig.values()
            if type(item) is self.tool.tool_class
        )

    def precheck_locks(self) -> None:
        from app.plugin.errors import PluginPrecheckError

        for entry in self.instances():
            if _locked_subtree(entry):
                raise PluginPrecheckError(f"工具配置 {entry.uid} 正在使用")

    async def system_enable(self) -> None:
        from app.core import Config, Plugin

        tools = Config.ToolConfig
        uid = self.record.uid
        cls = self.tool.tool_class
        for owner, registration in Plugin.tool_types.items():
            if owner != uid and (
                registration.key == self.tool.key
                or registration.tool_class.__name__ == cls.__name__
            ):
                raise ValueError(
                    f"工具类型键或配置类名重复：{self.tool.key} / {cls.__name__}"
                )
        async with config_manager.transaction():
            self._tool_type_added = await _register_type(tools, cls)
            if tools.activation_state == NodeState.ACTIVE:
                await ensure_tool_entry(tools, cls)
        Plugin.tool_types[uid] = self.tool

    async def system_disable(self) -> None:
        from app.core import Config, Plugin

        await _remove_type(Config.ToolConfig, self.tool.tool_class)
        Plugin.tool_types.pop(self.record.uid, None)
        self._tool_type_added = False

    async def system_rollback(
        self,
        during: PluginState,
        lifecycle_context: LifecycleContext,
        exc: BaseException,
    ) -> None:
        _ = (lifecycle_context, exc)
        from app.core import Config, Plugin

        uid = self.record.uid
        if during != PluginState.ENABLING:
            return
        if self._tool_type_added:
            await _remove_type(Config.ToolConfig, self.tool.tool_class)
            self._tool_type_added = False
        if Plugin.tool_types.get(uid) is self.tool:
            Plugin.tool_types.pop(uid, None)
