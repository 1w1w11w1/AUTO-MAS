"""宿主按启用实例授予的配置访问能力。SDK 不返回可沿父链跨记录写入的节点。"""

from __future__ import annotations

import weakref
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any, Literal
from uuid import UUID

from app.config import ConfigEntry, config_manager
from app.config.wire import validated_patch

from .calls import CallGate
from .errors import PluginBusyError

type ConfigKind = Literal["script", "plan", "game", "tool"]


class ConfigHandle:
    """每次操作重新定位；删除后即使重用 UUID，旧句柄也不能操作新对象。"""

    def __init__(self, gate: CallGate, lookup: Callable[[], ConfigEntry]) -> None:
        self._gate = gate
        self._lookup = lookup
        with gate.active_call():
            entry = lookup()
            self._original = weakref.ref(entry)
            self.uid = entry.uid

    def _entry(self) -> ConfigEntry:
        entry = self._lookup()
        if entry is not self._original() or entry.deleted:
            raise PluginBusyError("配置已被替换，请重新获取")
        return entry

    def snapshot(self) -> dict[str, Any]:
        """只返回本记录的界面投影。子集合按 UUID 单独访问。"""
        with self._gate.active_call():
            entry = self._entry()
            return entry.model_dump(mode="json", exclude=set(entry._cfg_collection_fields))

    def child(self, collection: str, uid: UUID) -> ConfigHandle:
        def lookup() -> ConfigEntry:
            parent = self._entry()
            if collection not in parent._cfg_collection_fields:
                raise KeyError(collection)
            return getattr(parent, collection)[uid]

        return ConfigHandle(self._gate, lookup)

    async def update(self, data: dict[str, Any]) -> None:
        """与宿主设置页使用相同的字段、权限和校验规则。"""
        with self._gate.active_call():
            async with config_manager.execution_gate():
                entry = self._entry()
                patch = validated_patch(entry, data)
                await entry.update(patch)

    async def flush(self) -> None:
        """等待所在文件保存，不能刷写其他文件。"""
        with self._gate.active_call():
            async with config_manager.execution_gate():
                await config_manager.flush_root(self._entry().root)


class PluginConfigs:
    """宿主注入一次。调用方只提供业务种类与 UUID，归属由宿主解析。"""

    def __init__(
        self, gate: CallGate, resolve: Callable[[ConfigKind | None, UUID | None], ConfigEntry]
    ) -> None:
        self._gate = gate
        self._resolve = resolve

    @property
    def settings(self) -> ConfigHandle:
        return ConfigHandle(self._gate, lambda: self._resolve(None, None))

    def get(self, kind: ConfigKind, uid: UUID) -> ConfigHandle:
        return ConfigHandle(self._gate, lambda: self._resolve(kind, uid))

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        """把多个句柄上的编辑作为一组提交，沿用宿主的事务边界。"""
        with self._gate.active_call():
            async with config_manager.transaction(new_boundary=True):
                yield
