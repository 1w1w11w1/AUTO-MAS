"""一记录一文件配置隔离存储层与一次性旧 YAML 导入器。

设计理念：
- 不依赖数据库（SQLite），直接靠 ``<collection>/<uid>.json`` 实现物理隔离：
  修改记录 A 只原子替换 A 的文件；停用或损坏的 B 连 ``open()`` 都不会调用。
- 文件名即 UID，由操作系统保证唯一性。
- 排序独立存于 ``order.json``；重排不影响任何记录文件字节，缺席插件的 UID 原位保留。
- 迁移复用 ``DocumentPipeline``（``@add_step`` 自动递增 ``schema_version``），
  未知字段与密文在插件缺席期间原样透传。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import yaml

from app.core.config.migrations.pipeline import (
    DocumentPipeline,
    MigrationError,
    UnsupportedFutureVersionError,
)

CollectionName = Literal["scripts", "plans", "games", "tools"]
SUPPORTED_COLLECTIONS: tuple[CollectionName, ...] = (
    "scripts",
    "plans",
    "games",
    "tools",
)
_SAFE_UID_RE = re.compile(r"^[A-Za-z0-9._-]+$")

LEGACY_COLLECTION_FILES: dict[CollectionName, str] = {
    "scripts": "scripts.yaml",
    "plans": "plans.yaml",
    "games": "games.yaml",
    "tools": "plugin_tools.yaml",
}


class RecordStoreError(ValueError):
    """记录存储格式非法、UID 非法或越界访问。"""


@dataclass(frozen=True)
class RecordEnvelope:
    """磁盘上的单条独立记录信封。"""

    uid: str
    collection: CollectionName
    plugin_id: str
    type_name: str
    schema_version: int
    data: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "uid": self.uid,
            "collection": self.collection,
            "plugin_id": self.plugin_id,
            "type_name": self.type_name,
            "data": self.data,
        }


@dataclass(frozen=True)
class LegacyImportSummary:
    """一次性旧混装 YAML 导入结果。"""

    imported_records: int
    skipped_existing: int
    backed_up_files: tuple[str, ...]
    imported_plugins: int


def _validate_uid(uid: str) -> str:
    if not uid or not _SAFE_UID_RE.match(uid) or uid in {".", ".."}:
        raise RecordStoreError(f"非法记录 UID: {uid!r}")
    return uid


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def schema_fingerprint(schema: Mapping[str, Any]) -> str:
    """计算 Pydantic ``model_json_schema()`` 的稳定结构指纹（忽略标题/描述等非结构文本）。"""

    def _strip_docs(node: Any) -> Any:
        if isinstance(node, dict):
            return {
                key: _strip_docs(value)
                for key, value in sorted(node.items())
                if key not in {"title", "description", "examples"}
            }
        if isinstance(node, list):
            return [_strip_docs(item) for item in node]
        return node

    canonical = json.dumps(
        _strip_docs(schema), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def check_schema_drift(
    *,
    snapshot_path: Path,
    current_schema: Mapping[str, Any],
    pipeline: DocumentPipeline,
) -> tuple[bool, str]:
    """核对模型 JSON Schema 是否相对冻结快照发生了破坏性变化。

    返回 ``(ok, reason)``：
    - 无历史快照或结构指纹未变：``(True, "unchanged")``。
    - 仅新增带默认值的可选字段且未删除/改名/改类型：``(True, "compatible_addition")``。
    - 发生破坏性变更但未通过 ``@pipeline.add_step`` 递增版本：``(False, 原因)``。
    """
    if not snapshot_path.is_file():
        return True, "no_baseline"
    baseline = json.loads(snapshot_path.read_text(encoding="utf-8"))
    old_schema = baseline["schema"]
    old_version = baseline["version"]

    if schema_fingerprint(old_schema) == schema_fingerprint(current_schema):
        return True, "unchanged"

    breaking: list[str] = []
    old_props = old_schema.get("properties") or {}
    new_props = current_schema.get("properties") or {}
    old_req = set(old_schema.get("required") or [])
    new_req = set(current_schema.get("required") or [])

    for removed in sorted(set(old_props) - set(new_props)):
        breaking.append(f"删除字段 {removed!r}")
    for added in sorted(new_req - old_req):
        if added not in old_props:
            breaking.append(f"新增必填字段 {added!r}")
    for shared in sorted(set(old_props) & set(new_props)):
        if schema_fingerprint(old_props[shared]) != schema_fingerprint(
            new_props[shared]
        ):
            breaking.append(f"字段结构变化 {shared!r}")

    if not breaking:
        return True, "compatible_addition"
    if pipeline.target > old_version:
        return True, "migrated"
    return (
        False,
        f"检测到破坏性结构变更（{'、'.join(breaking)}），但未在 DocumentPipeline 中追加 @add_step（当前版本仍为 {pipeline.target}）",
    )


class RecordStore:
    """基于 ``<root>/<collection>/<uid>.json`` 的物理隔离配置存储。"""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.order_path = root / "order.json"
        self.plugins_path = root / "plugins.json"

    def record_path(self, collection: CollectionName, uid: str) -> Path:
        return self.root / collection / f"{_validate_uid(uid)}.json"

    def list_uids(self, collection: CollectionName) -> list[str]:
        """按 ``order.json`` 返回集合内存在的全部 UID（只枚举文件名，不读取文件内容）。"""
        col_dir = self.root / collection
        if not col_dir.is_dir():
            return []
        on_disk = {p.stem for p in col_dir.glob("*.json") if p.is_file()}
        stored_order = self.read_order().get(collection, [])
        ordered = [uid for uid in stored_order if uid in on_disk]
        ordered.extend(sorted(on_disk - set(ordered)))
        return ordered

    def has_collection_dir(self, collection: CollectionName) -> bool:
        """集合是否已切换为一记录一文件目录布局。"""
        col_dir = self.root / collection
        return col_dir.is_dir()

    def load_collection_dict(self, collection: CollectionName) -> dict[str, Any]:
        """只读组装 ``{order, data}`` 视图，供求解输入、诊断等旁路读取方复用。"""
        order: list[dict[str, str]] = []
        data: dict[str, Any] = {}
        for uid_str in self.list_uids(collection):
            raw = json.loads(
                self.record_path(collection, uid_str).read_text(encoding="utf-8")
            )
            if not isinstance(raw, dict):
                raise RecordStoreError(f"记录顶层必须为对象: {collection}/{uid_str}")
            order.append(
                {
                    "uid": str(raw.get("uid", uid_str)),
                    "type": str(raw.get("type_name", "")),
                }
            )
            payload = raw.get("data")
            data[str(raw.get("uid", uid_str))] = (
                payload if isinstance(payload, dict) else {}
            )
        return {"order": order, "data": data}

    def read_order(self) -> dict[str, list[str]]:
        if not self.order_path.is_file():
            return {}
        raw = json.loads(self.order_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise RecordStoreError("order.json 顶层必须为对象")
        return {
            str(k): [str(item) for item in v]
            for k, v in raw.items()
            if isinstance(v, list)
        }

    def set_visible_order(
        self, collection: CollectionName, visible_uids: list[str]
    ) -> list[str]:
        """重排可见记录顺序，同时让未出现在 ``visible_uids`` 中的缺席记录原位保留。"""
        full = list(self.read_order().get(collection, []))
        for uid in self.list_uids(collection):
            if uid not in full:
                full.append(uid)
        visible_set = set(visible_uids)
        if len(visible_set) != len(visible_uids):
            raise RecordStoreError("visible_uids 存在重复项")
        missing_targets = visible_set - set(full)
        if missing_targets:
            raise RecordStoreError(f"排序包含未知 UID: {sorted(missing_targets)}")

        reordered = iter(visible_uids)
        merged = [next(reordered) if uid in visible_set else uid for uid in full]
        all_orders = self.read_order()
        all_orders[collection] = merged
        _atomic_write_json(self.order_path, all_orders)
        return merged

    def read_record(
        self,
        collection: CollectionName,
        uid: str,
        *,
        pipeline: DocumentPipeline | None = None,
        backup_dir: Path | None = None,
    ) -> RecordEnvelope:
        """读取单条记录；若提供 ``pipeline``，先原子执行线性接力迁移。"""
        path = self.record_path(collection, uid)
        if not path.is_file():
            raise FileNotFoundError(path)
        if pipeline is not None:
            pipeline.migrate_file(path, backup_dir=backup_dir)
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise RecordStoreError(f"记录顶层必须为对象: {path}")
        version = raw.get("schema_version", 1)
        if not isinstance(version, int) or isinstance(version, bool):
            raise MigrationError(
                f"记录 schema_version 必须为整数: {path} ({version!r})"
            )
        if pipeline is not None and version > pipeline.target:
            raise UnsupportedFutureVersionError(version, pipeline.target)
        return RecordEnvelope(
            uid=str(raw["uid"]),
            collection=collection,
            plugin_id=str(raw.get("plugin_id", "")),
            type_name=str(raw.get("type_name", "")),
            schema_version=version,
            data=raw.get("data") if isinstance(raw.get("data"), dict) else {},
        )

    def write_record(
        self,
        collection: CollectionName,
        uid: str,
        *,
        plugin_id: str,
        type_name: str,
        data: dict[str, Any],
        schema_version: int = 1,
        caller_plugin_id: str | None = None,
    ) -> RecordEnvelope:
        """原子写入单条记录；传 ``caller_plugin_id`` 时阻止跨插件误写。"""
        safe_uid = _validate_uid(uid)
        path = self.record_path(collection, safe_uid)
        if caller_plugin_id is not None and path.is_file():
            existing = json.loads(path.read_text(encoding="utf-8"))
            owner = str(existing.get("plugin_id", ""))
            if owner and owner != caller_plugin_id:
                raise RecordStoreError(
                    f"插件 {caller_plugin_id!r} 无权修改属于 {owner!r} 的记录 {safe_uid!r}"
                )
        envelope = RecordEnvelope(
            uid=safe_uid,
            collection=collection,
            plugin_id=plugin_id,
            type_name=type_name,
            schema_version=schema_version,
            data=data,
        )
        _atomic_write_json(path, envelope.to_dict())

        all_orders = self.read_order()
        order = all_orders.get(collection, [])
        if safe_uid not in order:
            order.append(safe_uid)
            all_orders[collection] = order
            _atomic_write_json(self.order_path, all_orders)
        return envelope

    def delete_record(
        self,
        collection: CollectionName,
        uid: str,
        *,
        caller_plugin_id: str | None = None,
    ) -> bool:
        """显式删除单条记录并移除对应排序项。"""
        safe_uid = _validate_uid(uid)
        path = self.record_path(collection, safe_uid)
        if not path.is_file():
            return False
        if caller_plugin_id is not None:
            existing = json.loads(path.read_text(encoding="utf-8"))
            owner = str(existing.get("plugin_id", ""))
            if owner and owner != caller_plugin_id:
                raise RecordStoreError(
                    f"插件 {caller_plugin_id!r} 无权删除属于 {owner!r} 的记录 {safe_uid!r}"
                )
        path.unlink()
        all_orders = self.read_order()
        order = all_orders.get(collection, [])
        if safe_uid in order:
            all_orders[collection] = [item for item in order if item != safe_uid]
            _atomic_write_json(self.order_path, all_orders)
        return True

    def read_plugin_states(self) -> dict[str, dict[str, Any]]:
        if not self.plugins_path.is_file():
            return {}
        raw = json.loads(self.plugins_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise RecordStoreError("plugins.json 顶层必须为对象")
        return {str(k): dict(v) for k, v in raw.items() if isinstance(v, dict)}

    def set_plugin_enabled(self, plugin_id: str, enabled: bool) -> None:
        """只更新目标启用状态（重启生效），不触碰任何业务记录文件。"""
        states = self.read_plugin_states()
        entry = states.setdefault(plugin_id, {})
        entry["enabled"] = bool(enabled)
        _atomic_write_json(self.plugins_path, states)

    def disabled_plugin_ids(self) -> set[str]:
        return {
            plugin_id
            for plugin_id, state in self.read_plugin_states().items()
            if state.get("enabled") is False
        }


def import_legacy_yaml_collections(
    legacy_config_dir: Path,
    store: RecordStore,
    *,
    type_to_plugin: Mapping[str, str] | None = None,
) -> LegacyImportSummary:
    """一次性将旧混装 YAML 拆成 ``<collection>/<uid>.json``。

    - 原 YAML 文件只读拷贝为 ``*.legacy.bak`` 留存，绝不覆盖已有单记录文件。
    - 未知类型与密文原样写入 ``data``，无需原插件在场。
    """
    mapping = type_to_plugin or {}
    imported_records = 0
    skipped_existing = 0
    backed_up: list[str] = []
    all_orders = store.read_order()

    for collection, filename in LEGACY_COLLECTION_FILES.items():
        yaml_path = legacy_config_dir / filename
        if not yaml_path.is_file():
            continue
        raw = yaml.safe_load(yaml_path.read_text(encoding="utf-8")) or {}
        if not isinstance(raw, dict):
            raise RecordStoreError(f"旧混装 YAML 顶层必须为映射: {yaml_path}")

        bak_path = yaml_path.with_name(f"{yaml_path.name}.legacy.bak")
        if not bak_path.exists():
            shutil.copy2(yaml_path, bak_path)
        backed_up.append(bak_path.name)

        data_map = raw.get("data") or {}
        order_items = raw.get("order") or []
        order_uids: list[str] = []
        uid_types: dict[str, str] = {}
        for item in order_items:
            if isinstance(item, dict) and "uid" in item:
                uid = str(item["uid"])
                order_uids.append(uid)
                if "type" in item:
                    uid_types[uid] = str(item["type"])
        for uid in data_map:
            uid_s = str(uid)
            if uid_s not in order_uids:
                order_uids.append(uid_s)

        for uid in order_uids:
            if uid not in data_map:
                continue
            target = store.record_path(collection, uid)
            if target.exists():
                skipped_existing += 1
                continue
            type_name = uid_types.get(uid, "")
            plugin_id = mapping.get(type_name, "")
            payload = data_map[uid]
            if not isinstance(payload, dict):
                raise RecordStoreError(f"旧记录载荷必须为映射: {yaml_path} -> {uid}")
            store.write_record(
                collection,
                uid,
                plugin_id=plugin_id,
                type_name=type_name,
                data=payload,
                schema_version=1,
            )
            imported_records += 1

        all_orders[collection] = order_uids

    _atomic_write_json(store.order_path, all_orders)

    imported_plugins = 0
    registry_yaml = legacy_config_dir / "plugin_registry.yaml"
    if registry_yaml.is_file():
        raw_reg = yaml.safe_load(registry_yaml.read_text(encoding="utf-8")) or {}
        reg_bak = registry_yaml.with_name(f"{registry_yaml.name}.legacy.bak")
        if not reg_bak.exists():
            shutil.copy2(registry_yaml, reg_bak)
        backed_up.append(reg_bak.name)
        states = store.read_plugin_states()
        for entry in (raw_reg.get("data") or {}).values():
            if not isinstance(entry, dict):
                continue
            info = entry.get("Info") or entry.get("info") or {}
            name = info.get("PluginName") or info.get("plugin_name")
            if not name:
                continue
            plugin_id = str(name)
            if plugin_id not in states:
                enabled = info.get("Enabled", info.get("enabled", True))
                states[plugin_id] = {
                    "enabled": bool(enabled),
                    "version": str(info.get("Version", info.get("version", ""))),
                }
                imported_plugins += 1
        _atomic_write_json(store.plugins_path, states)

    return LegacyImportSummary(
        imported_records=imported_records,
        skipped_existing=skipped_existing,
        backed_up_files=tuple(backed_up),
        imported_plugins=imported_plugins,
    )
