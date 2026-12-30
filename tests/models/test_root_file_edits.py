"""普通配置根统一走 FileEdits + 无事务 preview 预检的契约验证。"""

from __future__ import annotations

from copy import deepcopy
from uuid import uuid4

import pytest

from app.config import (
    ConfigAggregateError,
    ConfigCollection,
    ConfigFileConflict,
    config_manager,
)
from app.models.config import (
    GlobalConfig,
    PluginMeta,
    PluginRecord,
    PluginRegistryCollection,
    QueueConfig,
    ToolsConfig,
)
from app.plugin.runtime.registry_read import registry_infos
from app.utils import io

pytestmark = pytest.mark.asyncio


async def test_setting_root_preserves_unknowns_detects_conflict_and_rejects_bad_batch(
    tmp_path,
):
    path = tmp_path / "setting.yaml"
    hook_uid = uuid4()
    document = {
        "opaque": {"v": 1},
        "Function": {"IfAllowSleep": False, "future_flag": True},
        "Notify_CustomWebhooks": {
            "order": [{"uid": str(hook_uid), "type": "Webhook"}],
            "data": {
                str(hook_uid): {
                    "Info": {"Name": "hook-1", "future_hook": 42},
                    "Data": {"Method": "POST"},
                }
            },
        },
    }
    io.write_file(path, document)
    original = path.read_bytes()
    setting = GlobalConfig.build(file=path)
    try:
        await setting.activate()
        written: set = set()
        await config_manager.flush(written=written)
        assert path not in written
        assert path.read_bytes() == original

        # 同批前合法后非法：零信号、零内存改动、零写盘。
        seen_signals: list[str] = []

        @setting.connect(phase="runtime", kind="set")
        def on_set(_sender, event):
            seen_signals.append(f"{event.group}.{event.field}")

        try:
            setting.Function.IfAllowSleep = True
            setting.Update.FluxdownSegments = 999
            with pytest.raises(ConfigAggregateError):
                await setting.commit()
        finally:
            setting.disconnect(on_set, phase="runtime", kind="set")

        assert not seen_signals
        assert setting.Function.IfAllowSleep is False
        assert setting.Update.FluxdownSegments == 8
        await config_manager.flush()
        assert path.read_bytes() == original

        # 合法编辑只写修改字段，保留未知键（含嵌套集合成员）。
        expected = deepcopy(document)
        setting.Function.IfAllowSleep = True
        await setting.commit()
        setting.Notify_CustomWebhooks[hook_uid].Info.Name = "hook-renamed"
        await setting.Notify_CustomWebhooks[hook_uid].commit()
        await config_manager.flush()
        expected["Function"]["IfAllowSleep"] = True
        expected["Notify_CustomWebhooks"]["data"][str(hook_uid)]["Info"]["Name"] = (
            "hook-renamed"
        )
        assert io.read_dict_file(path) == expected

        # 外部修改触发 ConfigFileConflict，不覆盖外部内容，恢复基线后可重试落盘。
        baseline = path.read_bytes()
        external = io.read_dict_file(path)
        external["external_edit"] = "keep-me"
        io.write_file(path, external)

        setting.Function.IfSilence = True
        await setting.commit()
        with pytest.raises(ConfigFileConflict):
            await config_manager.flush_root(setting)
        with pytest.raises(ConfigAggregateError, match="ConfigFileConflict"):
            await config_manager.flush()
        assert io.read_dict_file(path) == external
        assert not config_manager.is_persisted(setting)

        path.write_bytes(baseline)
        await config_manager.flush()
        expected["Function"]["IfSilence"] = True
        assert io.read_dict_file(path) == expected
        assert config_manager.is_persisted(setting)
    finally:
        config_manager.unregister_root(setting)


async def test_queue_root_preserves_unknowns_detects_conflict_and_rejects_bad_batch(
    tmp_path, monkeypatch
):
    scripts = ConfigCollection.build([])
    await scripts.activate()
    monkeypatch.setitem(config_manager._collections, "ScriptConfig", scripts)

    path = tmp_path / "queues.yaml"
    queue_uid, item_uid = uuid4(), uuid4()
    document = {
        "future_root": {"keep": True},
        "order": [{"uid": str(queue_uid), "type": "QueueConfig"}],
        "data": {
            str(queue_uid): {
                "Info": {"Name": "Q1", "AfterAccomplishDelay": 5, "future": "v"},
                "QueueItem": {
                    "order": [{"uid": str(item_uid), "type": "QueueItem"}],
                    "data": {
                        str(item_uid): {
                            "Info": {"ScriptId": "-", "future_item": 1},
                        }
                    },
                },
            }
        },
    }
    io.write_file(path, document)
    original = path.read_bytes()
    queues = ConfigCollection[QueueConfig].build([QueueConfig], file=path)
    try:
        await queues.activate()
        written: set = set()
        await config_manager.flush(written=written)
        assert path not in written
        assert path.read_bytes() == original

        queue = queues[queue_uid]
        seen_signals: list[str] = []

        @queue.connect(phase="runtime", kind="set")
        def on_set(_sender, event):
            seen_signals.append(f"{event.group}.{event.field}")

        try:
            queue.Info.Name = "must-not-stick"
            queue.Info.AfterAccomplishDelay = 0
            with pytest.raises(ConfigAggregateError):
                await queue.commit()
        finally:
            queue.disconnect(on_set, phase="runtime", kind="set")

        assert not seen_signals
        assert queue.Info.Name == "Q1"
        assert queue.Info.AfterAccomplishDelay == 5
        await config_manager.flush()
        assert path.read_bytes() == original

        expected = deepcopy(document)
        queue.Info.Name = "Q1-edited"
        await queue.commit()
        await config_manager.flush()
        expected["data"][str(queue_uid)]["Info"]["Name"] = "Q1-edited"
        assert io.read_dict_file(path) == expected

        baseline = path.read_bytes()
        external = io.read_dict_file(path)
        external["external_flag"] = True
        io.write_file(path, external)

        queue.Info.AfterAccomplishDelay = 10
        await queue.commit()
        with pytest.raises(ConfigFileConflict):
            await config_manager.flush_root(queues)
        assert io.read_dict_file(path) == external
        assert not config_manager.is_persisted(queues)

        path.write_bytes(baseline)
        await config_manager.flush()
        expected["data"][str(queue_uid)]["Info"]["AfterAccomplishDelay"] = 10
        assert io.read_dict_file(path) == expected
        assert config_manager.is_persisted(queues)
    finally:
        config_manager.unregister_root(queues)


async def test_ordinary_roots_initialize_empty_files_with_valid_shapes(tmp_path):
    tools = ToolsConfig.build(file=tmp_path / "tools.yaml")
    accounts = tools.GameSign_Accounts
    config_manager.register_root(accounts, tmp_path / "game_sign_accounts.yaml")
    registry = PluginRegistryCollection.build(
        [PluginRecord], file=tmp_path / "plugin_registry.yaml"
    )
    catalog = ConfigCollection[PluginMeta].build(
        [PluginMeta], file=tmp_path / "plugin_catalog.yaml"
    )
    roots = (tools, accounts, registry, catalog)
    try:
        for root in roots:
            await root.activate()
        await config_manager.flush()
        assert io.read_dict_file(tmp_path / "tools.yaml") == {}
        assert io.read_dict_file(tmp_path / "game_sign_accounts.yaml") == {
            "order": [],
            "data": {},
        }
        assert io.read_dict_file(tmp_path / "plugin_registry.yaml") == {
            "order": [],
            "data": {},
        }
        assert io.read_dict_file(tmp_path / "plugin_catalog.yaml") == {
            "order": [],
            "data": {},
        }
        assert list(registry_infos(tmp_path / "plugin_registry.yaml")) == []
    finally:
        for root in roots:
            config_manager.unregister_root(root)
