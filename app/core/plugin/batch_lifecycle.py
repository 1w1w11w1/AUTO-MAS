"""在线插件批次。旧进程只做备份契约校验、封口排空与刷盘，发行包切换交给 Runtime。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from packaging.utils import canonicalize_name
from packaging.version import Version

from app.config import UiVisibility, config_manager
from app.core.operation_backup import (
    BackupSnapshot,
    batch_digest,
    checkpoint_databases,
)
from app.core.operation_restore import _active_path, _record, check_location
from app.plugin.types import PluginCodeDrift, PluginState
from app.utils.common.log_flow.session import LogFlowSession


def fingerprint(value: object) -> str:
    wire = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + hashlib.sha256(wire.encode()).hexdigest()


def plan_batch(
    operation_id: str,
    instance: str,
    lock: str,
    targets: dict[str, str],
    removals: list[str],
    installs: dict[str, str],
) -> dict:
    """以锁定版本判定本批变更项并生成摘要，变更在重启后由 Runtime 统一生效。"""
    from app.core import Config

    registry = Config.plugin_registry
    removed = set(removals)
    if len(removed) != len(removals) or removed.intersection(installs):
        raise ValueError("插件批次选择冲突")
    roots: dict[str, str] = {}
    enabled: dict[str, bool] = {}
    running: dict[str, dict[str, str]] = {}
    disabled: list[str] = []
    missing: set[str] = set()
    for record in registry.values():
        info = record.info
        name = info.plugin_name
        if info.source != "installed" or info.is_core or info.is_local:
            continue
        package = canonicalize_name(info.package_name)
        if name in installs and canonicalize_name(installs[name]) != package:
            raise ValueError(f"{name} 登记与目标发行包不一致")
        if info.state == PluginState.ENABLED:
            running[name] = {
                "package": package,
                "version": info.version,
                "uid": str(record.uid),
            }
        if not info.enabled and not info.auto_registered:
            disabled.append(name)
        if info.code_drift == PluginCodeDrift.PACKAGE_REMOVED:
            missing.add(name)
            if package in targets and name not in installs:
                raise ValueError(f"{name} 环境缺失，请先到插件市场手动补装")
            if name not in installs:
                continue
        enabled[name] = info.enabled
        if name in removed:
            if package in targets:
                raise ValueError(f"{name} 仍被目标环境依赖")
            roots[name] = "unload"
        elif package not in targets:
            raise ValueError(f"目标锁隐式移除了 {name}")
        elif name in missing:
            roots[name] = "restore"
        elif Version(targets[package]) != Version(info.version):
            roots[name] = "reload"
    if removed - roots.keys():
        raise ValueError("卸载对象缺失，请重新预览")
    for name, requested_package in installs.items():
        if canonicalize_name(requested_package) not in targets:
            raise ValueError(f"目标锁缺少 {name}")
        if registry.by_name(name) is None:
            roots[name] = "install"
    items: list[dict[str, Any]] = []
    for name in sorted(roots):
        action = roots[name]
        record = registry.by_name(name)
        if action == "unload":
            assert record is not None
            record.check_removable()
            if record._vis_uninstall() != UiVisibility.SHOW:
                raise ValueError(f"{name} 当前不允许卸载")
        items.append(
            {
                "name": name,
                "action": action,
                "mounted": bool(record and record._plugin is not None),
                "uid": str(record.uid) if record else None,
                "enabled": record.info.enabled if record else False,
                "state": record.info.state.value if record else None,
                "version": record.info.version if record else None,
                "cleanup": [],
            }
        )
    result = {
        "operationId": operation_id,
        "instanceId": instance,
        "lock": lock,
        "targets": targets,
        "installs": installs,
        "removals": removals,
        "items": items,
        "enabled": enabled,
        "running": running,
        "disabled": sorted(disabled),
    }
    return {**result, "digest": fingerprint(result)}


def _receipt_path(root: Path, operation_id: str) -> Path:
    path = _active_path(root).parent / operation_id / "lifecycle.json"
    check_location(path)
    return path


def _save(path: Path, value: dict) -> None:
    tmp = path.with_suffix(".tmp")
    check_location(tmp)
    with tmp.open("x", encoding="utf8") as stream:
        json.dump(value, stream, ensure_ascii=False)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(tmp, path)


# 同一进程只保留最后一个成功批次。退出时先取走，回执缺失或状态变化也不遗留。
_pending_snapshots: dict[Path, tuple[str, BackupSnapshot]] = {}


def finalize_batch(root: Path) -> None:
    """在最后一次配置刷盘后生成独立退出证据，绝不重写原备份。"""
    pending = _pending_snapshots.pop(root.resolve(), None)
    path = _active_path(root)
    if not path.exists():
        return
    active = _record(path)
    if (
        active.get("kind") != "online_plugin_batch"
        or active.get("stage") != "handoff_pending"
    ):
        return
    if not active.get("backup", {}).get("lifecycle"):
        return
    snapshot = pending[1] if pending and pending[0] == active["operationId"] else None
    receipt = _receipt_path(root, active["operationId"])
    if not receipt.exists():
        return
    value = json.loads(receipt.read_bytes())
    if value.get("phase") == "prepared":
        return
    if value["digest"] != active["pluginBatch"]["lifecycle"]["digest"]:
        raise ValueError("插件操作回执不匹配")
    checkpoint_databases(root)
    value["postDigest"] = batch_digest(
        root, snapshot or BackupSnapshot.from_operation(active)
    )
    if not value["postDigest"]:
        raise ValueError("退出前数据库尚未停写")
    _save(receipt, value)


class BatchFlushError(RuntimeError):
    """在线归档前未确认写盘，必须保持封口。"""


def _work_items(plan: dict) -> list[dict[str, Any]]:
    return [
        item for item in plan["items"] if item["action"] not in ("install", "restore")
    ]


def _resolve_records(work: list[dict[str, Any]]) -> list[Any]:
    from app.core import Config

    records = []
    for item in work:
        entry = Config.plugin_registry.by_name(item["name"])
        if entry is None:
            raise ValueError("插件登记已变化，请重新预览")
        records.append(entry)
    return records


async def preview_blockers(plan: dict) -> list[dict[str, str]]:
    """只报告当前占用，实际执行仍独立复核两次。"""
    from app.core import Plugin
    from app.plugin.errors import PluginPrecheckError

    records = _resolve_records(_work_items(plan))
    try:
        await Plugin._precheck_teardown(records)
    except PluginPrecheckError as error:
        return (error.payload or {}).get("blockers", [])
    return []


@dataclass(frozen=True)
class PreparedBatch:
    """已落盘并完成在线备份的批次快照，不跨请求持锁。"""

    plan: dict[str, Any]
    owner: str
    lease: str
    snapshot: BackupSnapshot


_prepared: dict[str, PreparedBatch] = {}


async def reserve_batch(
    root: Path, op: str, owner: str, lease: str, digest: str, instance: str
) -> dict:
    from app.core import Plugin
    from app.core.change_drain import ChangeGate
    from app.core.operation_backup import publish_backup

    active = _record(_active_path(root))
    plan = dict(active["pluginBatch"]["lifecycle"])
    plan.pop("blockers", None)
    if (
        active["operationId"] != op
        or active["kind"] != "online_plugin_batch"
        or active["stage"] != "backing_up"
        or plan["operationId"] != op
        or plan["instanceId"] != instance
        or plan["digest"] != digest
        or lease in _prepared
    ):
        raise ValueError("在线备份授权已失效")
    receipt = _receipt_path(root, op)
    if receipt.exists():
        saved = json.loads(receipt.read_bytes())
        if saved.get("phase") != "prepared":
            raise ValueError("本操作已执行过，不能重新备份")
    if Plugin._busy.locked():
        raise ValueError("插件正在变更，请稍后重试")
    records = _resolve_records(_work_items(plan))
    snapshot = BackupSnapshot.from_operation(active)
    with ChangeGate.backup_window(owner):
        async with Plugin._busy:
            await Plugin._precheck_teardown(records)
            async with Plugin._pause_owners([r.uid for r in records]):
                await Plugin._precheck_teardown(records)
                await LogFlowSession.retry_unconfirmed_workers()
                with LogFlowSession.block_new_shared_environment_readers():
                    if LogFlowSession.has_shared_environment_readers():
                        raise ValueError("独立进程仍在使用插件环境")
                    async with config_manager.execution_gate():
                        try:
                            await config_manager.flush()
                        except Exception as error:
                            raise BatchFlushError(
                                "配置刷盘未完成，请保留现场并修复"
                            ) from error
                        current = plan_batch(
                            plan["operationId"],
                            plan["instanceId"],
                            plan["lock"],
                            plan["targets"],
                            plan["removals"],
                            plan["installs"],
                        )
                        if current != plan:
                            raise ValueError("配置或插件状态已变化，请重新预览")
                        backup = await asyncio.to_thread(
                            publish_backup, root, op, snapshot=snapshot
                        )
                        if not backup.get("sourceDigest"):
                            raise ValueError("归档时仍有写入，请重试")
                        receipt.parent.mkdir(exist_ok=True)
                        _save(
                            receipt,
                            {
                                "operationId": op,
                                "digest": plan["digest"],
                                "phase": "prepared",
                            },
                        )
                        _prepared[lease] = PreparedBatch(plan, owner, lease, snapshot)
                        return backup


async def decide_batch(
    root: Path, op: str, lease: str, owner: str, digest: str
) -> dict:
    prepared = _prepared.get(lease)
    if prepared is None:
        receipt = _receipt_path(root, op)
        if receipt.exists():
            saved = json.loads(receipt.read_bytes())
            if (
                saved.get("phase") != "prepared"
                and saved.get("operationId") == op
                and saved.get("digest") == digest
            ):
                return saved
        raise ValueError("未找到同一租约的备份，禁止执行")
    if (
        prepared.owner != owner
        or prepared.plan["operationId"] != op
        or prepared.plan["digest"] != digest
    ):
        raise ValueError("执行决定与预览或租约不一致")
    from app.core.change_drain import ChangeGate

    ChangeGate.commit_lifecycle(owner, lease)
    _prepared.pop(lease, None)
    return await run_batch(prepared.plan, execute=True, snapshot=prepared.snapshot)


async def cancel_reserved(owner: str, lease: str | None) -> None:
    if not lease:
        return
    prepared = _prepared.get(lease)
    if prepared is not None and prepared.owner == owner:
        _prepared.pop(lease, None)


async def run_batch(
    plan: dict, *, execute: bool, snapshot: BackupSnapshot | None = None
) -> dict:
    """两次检查之间排空调用，并核对已持久化的预览与归档契约。"""
    from app.core import Config, Plugin

    root = Config.work_path
    op = plan["operationId"]
    receipt = _receipt_path(root, op)
    if receipt.exists():
        saved = json.loads(receipt.read_bytes())
        if saved.get("phase") != "prepared":
            if saved["digest"] != plan["digest"] or saved.get("operationId") != op:
                raise ValueError("操作号已用于其他预览")
            return saved
    work = _work_items(plan)
    if Plugin._busy.locked():
        raise ValueError("插件正在变更，请稍后重试")
    records = _resolve_records(work)
    async with Plugin._busy:
        await Plugin._precheck_teardown(records)
        async with Plugin._pause_owners([r.uid for r in records]):
            await Plugin._precheck_teardown(records)
            await LogFlowSession.retry_unconfirmed_workers()
            with LogFlowSession.block_new_shared_environment_readers():
                if LogFlowSession.has_shared_environment_readers():
                    raise ValueError("独立进程仍在使用插件环境")
                if not execute:
                    return {"digest": plan["digest"]}
                async with config_manager.execution_gate():
                    active = _record(_active_path(root))
                    backup = active["backup"]
                    if (
                        active["operationId"] != op
                        or active["stage"] != "handoff_pending"
                        or active["kind"] != "online_plugin_batch"
                        or not backup.get("lifecycle")
                        or (
                            snapshot is not None
                            and BackupSnapshot.from_operation(active).roots
                            != snapshot.roots
                        )
                        or {
                            k: v
                            for k, v in active["pluginBatch"]["lifecycle"].items()
                            if k != "blockers"
                        }
                        != plan
                        or active["lock"]["sha256"] != plan["lock"]
                    ):
                        raise ValueError("未确认对应的执行计划")
                    written: set[Path] = set()
                    await config_manager.flush(written=written)
                    effective_snapshot = snapshot or BackupSnapshot.from_operation(
                        active
                    )
                    current = await asyncio.to_thread(
                        batch_digest, root, effective_snapshot, written, unchanged=True
                    )
                    if not current or current != backup["beforeDigest"]:
                        raise ValueError("归档后数据发生变化，请重新预览")
                    receipt.parent.mkdir(exist_ok=True)
                    result: dict[str, Any] = {
                        "operationId": op,
                        "digest": plan["digest"],
                        "items": [
                            {
                                "name": i["name"],
                                "action": i["action"],
                                "status": "done",
                                "unloadHook": "not_mounted"
                                if i["action"] == "unload" and not i["mounted"]
                                else None,
                            }
                            for i in work
                        ],
                        "success": True,
                    }
                    _save(receipt, result)
                    _pending_snapshots.clear()
                    _pending_snapshots[root.resolve()] = (op, effective_snapshot)
                    return result
