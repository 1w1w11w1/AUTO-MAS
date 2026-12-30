"""插件配置仅暂存已编码的变更。文件原文只在加载、导出和刷盘时存在。"""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import UUID

from app.utils import io

from ..errors import ConfigFileConflict

type MappingData = dict[str, Any]
type Edit = Callable[[MappingData], None]
type Location = tuple[str | UUID, ...]


def _child(parent: MappingData, key: str) -> MappingData:
    # YAML 别名可能共用容器，不能原地改动另一个记录。
    child = dict(parent.get(key) or {})
    parent[key] = child
    return child


def _target(document: MappingData, path: Location) -> MappingData:
    for step in path:
        if isinstance(step, UUID):
            data = _child(document, "data")
            key = str(step)
            document = dict(data[key] or {})
            data[key] = document
        else:
            document = _child(document, step)
    return document


def replace_document(document: MappingData) -> Edit:
    snapshot = deepcopy(document)

    def apply(target: MappingData) -> None:
        target.clear()
        target.update(deepcopy(snapshot))

    return apply


def update_fields(patch: MappingData) -> Edit:
    def apply(record: MappingData) -> None:
        for group, values in patch.items():
            _child(record, group).update(deepcopy(values))

    return apply


def put_member(uid: UUID, kind: str, value: MappingData, replace: bool) -> Edit:
    def apply(collection: MappingData) -> None:
        key = str(uid)
        row = {"uid": key, "type": kind}
        order = collection.get("order") or []
        if replace:
            collection["order"] = [
                row if UUID(str(item["uid"])) == uid else item for item in order
            ]
        else:
            collection["order"] = [*order, row]
        # 后续指令可能继续修改新记录，失败重试时必须从初始值重放。
        _child(collection, "data")[key] = deepcopy(value)

    return apply


def remove_member(uid: UUID) -> Edit:
    def apply(collection: MappingData) -> None:
        del _child(collection, "data")[str(uid)]
        collection["order"] = [
            row for row in collection["order"] if UUID(str(row["uid"])) != uid
        ]

    return apply


def reorder(order: tuple[UUID, ...]) -> Edit:
    def apply(collection: MappingData) -> None:
        rows = {UUID(str(row["uid"])): row for row in collection["order"]}
        movable = set(order)
        pending = iter(order)
        collection["order"] = [
            rows[next(pending)] if uid in movable else row for uid, row in rows.items()
        ]

    return apply


class FileEdits:
    """执行门内按提交顺序重放。写入失败不推进基线，也不丢弃队列。"""

    def __init__(self, path: Path, *, empty: MappingData | None = None) -> None:
        self.path = path
        self.pending: list[tuple[Location, Edit]] = []
        self.baseline: bytes | None = None
        self._empty: MappingData = dict(empty or {})

    def _read(self) -> tuple[MappingData, bytes | None]:
        if not self.path.is_file():
            return deepcopy(self._empty), None
        raw = self.path.read_bytes()
        return io.read_dict_file(self.path, allow_empty=True, raw=raw), sha256(
            raw
        ).digest()

    def load(self) -> MappingData:
        document, self.baseline = self._read()
        return document

    def snapshot(self) -> MappingData:
        document, digest = self._read()
        if digest != self.baseline:
            raise ConfigFileConflict("配置文件已被外部修改，未覆盖磁盘内容")
        for path, apply in self.pending:
            apply(_target(document, path))
        return document

    def save(self) -> bool:
        if not self.pending and self.baseline is not None and self.path.is_file():
            return False
        payload = self.snapshot()
        encoded = io.encode_file(self.path, payload)
        digest = sha256(encoded).digest()
        changed = digest != self.baseline
        if changed:
            io.atomic_write(self.path, encoded)
            self.baseline = digest
        self.pending.clear()
        return changed
