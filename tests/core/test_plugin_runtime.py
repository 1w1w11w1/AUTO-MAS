"""插件引导、配置所有权及公开调用收敛的隔离集成。"""

import asyncio
import json
import sys
from typing import cast

import pytest
from pydantic import Field

from app.config import ConfigCollection, ConfigGroup, config_manager
from app.core.plugin.manager import _PluginManager
from app.models.config import (
    PluginConfig,
    PluginMeta,
    PluginRecord,
    PluginRegistryCollection,
)
from app.plugin.base import BasePlugin, ScriptAdapterPlugin
from app.plugin.calls import CallGate
from app.plugin.errors import (
    PluginBusyError,
    PluginOperationError,
    PluginPrecheckError,
)
from app.plugin.types import PluginState


def test_disable_button_stays_available_for_intent_left_on_faulty_record():
    """故障记录只要还留着启用意图就可停用，否则用户没法让出错的插件下次别再拉起。"""
    faulty = PluginRecord.build(
        info={"plugin_name": "faulty", "state": "fault_runtime", "enabled": True}
    )
    spent = PluginRecord.build(
        info={"plugin_name": "spent", "state": "fault_runtime", "enabled": False}
    )

    def editable(record: PluginRecord) -> bool:
        """按插件中心取值方式读出停用按钮是否可点。"""
        hints = record._get_ui_hints()["info"]
        return next(h for h in hints if h.get("field") == "disable").get(
            "editable", False
        )

    assert editable(faulty) is True
    assert editable(spent) is False


@pytest.mark.asyncio
@pytest.mark.parametrize("managed", [False, True])
async def test_bootstrap_core_with_separate_source_and_user_directories(
    isolated_app_paths, monkeypatch, tmp_path, managed
):
    """验证源码与用户工作目录分离时仍能发现 core SDK，并将用户配置保存在工作目录。"""
    config = isolated_app_paths
    registry = PluginRegistryCollection.build(
        [PluginRecord], file=config.config_path / "plugins-test.yaml"
    )
    catalog = ConfigCollection[PluginMeta].build([PluginMeta])
    await registry.activate()
    await catalog.activate()
    monkeypatch.setattr(config, "plugin_registry", registry)
    monkeypatch.setattr(config, "plugin_catalog", catalog)
    monkeypatch.syspath_prepend(
        str(config.source_path / "plugins" / "auto_mas_core" / "src")
    )
    if managed:
        app_root = tmp_path / "runtime-root"
        state = app_root / "runtime-state" / "environment.json"
        state.parent.mkdir(parents=True)
        state.write_text(json.dumps({"status": "ready_to_start"}), encoding="utf-8")
        venv = app_root / "runtime" / "environment" / "venv"
        venv.mkdir(parents=True)
        (venv / "auto-mas-managed-plugins.marker").touch()
        monkeypatch.setenv("AUTO_MAS_APP_ROOT", str(app_root))
        monkeypatch.setattr(
            sys, "prefix", str(app_root / "runtime" / "environment" / "venv")
        )
    legacy = config.plugins_path / "pypi"
    manager = _PluginManager()
    try:
        await manager.initialize()
        core = registry.by_name("auto_mas_core")
        assert core is not None
        assert core.info.is_core
        assert core.info.enabled
        assert core.info.state == PluginState.ENABLED
        if managed:
            assert core.info.source == "local"
            assert not legacy.exists()
            assert not hasattr(manager, "install")
            assert not hasattr(manager, "uninstall")
        await manager.shutdown()
        assert core.info.enabled
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("plugin_name", "version", "minimum"),
    [
        ("maa_adapter", "0.1.9", "0.1.10"),
        ("whimbox_adapter", "0.1.2", "0.1.3"),
        ("okww_adapter", "0.1.0", "0.1.2"),
    ],
)
async def test_declared_adapter_minimum_blocks_load_and_enable_without_configs(
    plugin_name, version, minimum, monkeypatch
):
    from app.plugin.runtime import loader, version_plugins

    # 只模拟声明了迁移下限的宿主，不依赖当前版本是否仍处于迁移期。
    project = f'[tool.auto-mas.config-signal-minimums]\n{plugin_name} = "{minimum}"\n'
    monkeypatch.setattr(
        version_plugins,
        "_active_minimums",
        lambda: version_plugins.config_signal_minimums(project),
    )

    def unexpected_load(_record):
        pytest.fail("旧插件在版本检查前被导入")

    monkeypatch.setattr(loader, "load", unexpected_load)
    record = PluginRecord.build(
        info={
            "plugin_name": plugin_name,
            "import_name": plugin_name,
            "state": "disabled",
            "source": "installed",
            "version": version,
        }
    )
    await record.activate()
    manager = _PluginManager()
    with pytest.raises(PluginPrecheckError) as load_error:
        await manager.load(record)
    assert load_error.value.payload["minimum"] == minimum
    assert record.info.state == PluginState.FAULT_LOAD

    # 独立验证启用入口的版本检查，加载失败态本身已禁止启用。
    record.info.state = PluginState.DISABLED
    await record.commit()
    record._plugin_cls = ScriptAdapterPlugin
    with pytest.raises(PluginPrecheckError) as enable_error:
        await manager.enable(record)
    assert enable_error.value.payload["minimum"] == minimum
    assert record.info.state == PluginState.DISABLED
    assert record._plugin is None


@pytest.mark.asyncio
async def test_unlisted_adapter_with_retired_config_hook_cannot_enable():
    class ThirdPartyAdapter(ScriptAdapterPlugin):
        async def on_user_added(self, script, user):
            raise AssertionError("旧钩子不再被宿主调用")

    record = PluginRecord.build(
        info={"plugin_name": "third_party", "state": "disabled", "source": "local"}
    )
    await record.activate()
    record._plugin_cls = ThirdPartyAdapter

    with pytest.raises(PluginPrecheckError, match="仍使用已停用的托管配置钩子"):
        await _PluginManager().enable(record)
    assert record.info.state == PluginState.DISABLED
    assert record._plugin is None


@pytest.mark.asyncio
async def test_retained_service_method_stops_admission_and_waits_inflight():
    """验证外部持有的服务方法在插件停止时拒绝新调用，同时等待已进入调用结束。"""
    gate = CallGate()
    started, release = asyncio.Event(), asyncio.Event()

    async def service():
        """提供可由测试事件延迟完成的真实异步调用，供验证生命周期等待。"""
        started.set()
        await release.wait()
        return 42

    retained = gate.wrap(service)
    active = asyncio.create_task(retained())
    await started.wait()
    gate.accepting = False
    with pytest.raises(PluginBusyError):
        await retained()
    drain = asyncio.create_task(gate.drain())
    await asyncio.sleep(0)
    assert not drain.done()
    release.set()
    assert await active == 42
    await drain


@pytest.mark.asyncio
async def test_self_drain_does_not_exclude_independent_child_call():
    """自禁用仍须等待在当前调用中创建的独立任务，不能把继承上下文当作同一调用。"""
    gate = CallGate()
    started, release = asyncio.Event(), asyncio.Event()

    async def child():
        """保持独立服务调用在途，供父调用请求排空。"""
        started.set()
        await release.wait()

    async def parent():
        """创建独立调用后请求自排空，必须等子调用退出才能继续。"""
        task = asyncio.create_task(gate.wrap(child)())
        try:
            await started.wait()
            gate.accepting = False
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(0.05):
                    await gate.drain()
            release.set()
            await task
            async with asyncio.timeout(1):
                await gate.drain()
        finally:
            release.set()
            await task

    await gate.wrap(parent)()


@pytest.mark.asyncio
async def test_config_save_failure_keeps_owned_root_registered(
    isolated_app_paths, monkeypatch
):
    """禁用写盘失败后再次启用保留设置。"""
    from app.utils.common import io

    class Settings(PluginConfig):
        class Data(ConfigGroup):
            value: str = "original"

        data: Data = Field(default_factory=Data)

    class Example(BasePlugin):
        config_class = Settings

    registry = PluginRegistryCollection.build([PluginRecord])
    await registry.activate()
    monkeypatch.setattr(isolated_app_paths, "plugin_registry", registry)
    uid = registry.add(
        PluginRecord,
        payload={
            "info": {
                "plugin_name": "example",
                "package_name": "example",
                "source": "installed",
                "state": "disabled",
            }
        },
    )
    await registry.commit()
    record = registry[uid]
    record._plugin_cls = Example
    manager = _PluginManager()
    await manager.enable(record)
    await config_manager.flush()
    root = record._config
    assert isinstance(root, Settings)
    path = isolated_app_paths.config_path / "plugins/example.yaml"
    write = io.atomic_write

    def fail(*args, **kwargs):
        """模拟磁盘空间不足导致配置写入失败。"""
        raise OSError("disk full")

    monkeypatch.setattr(io, "atomic_write", fail)
    root.data.value = "user unsaved setting"
    await root.commit()
    with pytest.raises(PluginOperationError, match="disk full"):
        await manager.disable(record)
    assert record._config is root
    assert config_manager.get_file(root) == path
    monkeypatch.setattr(io, "atomic_write", write)
    try:
        await manager.enable(record)
        assert isinstance(record._config, Settings)
        assert record._config.data.value == "user unsaved setting"
        await config_manager.flush()
        assert io.read_dict_file(path)["data"]["value"] == "user unsaved setting"
        assert (
            sum(
                config_manager.get_file(item) == path
                for item in config_manager.iter_persist_roots()
            )
            == 1
        )
    finally:
        if uid in registry and record.info.state == PluginState.ENABLED:
            await manager.disable(record)


@pytest.mark.asyncio
async def test_i18n_sources_keep_disabled_resources_and_remove_full_namespace(tmp_path):
    """验证插件停用仍保留语言资源，完整移除时删除该插件命名空间的全部消息。"""
    import json

    from app.core.i18n import LOCALE_FILES, I18nManager
    from app.plugin.types import plugin_locale

    core = tmp_path / "core"
    plugin = tmp_path / "plugin"
    core.mkdir()
    plugin.mkdir()
    for filename in LOCALE_FILES.values():
        (core / filename).write_text(
            json.dumps({"core.label": "Host"}), encoding="utf-8"
        )
    path = plugin / "en.json"
    path.write_text(json.dumps({"plugins.example.title": "Plugin"}), encoding="utf-8")
    manager = I18nManager(core)
    manager.set_plugin_sources({"example": plugin})
    first, revision = await manager.get_messages("en-US")
    assert (
        cast(dict[str, dict[str, str]], first["plugins"])["example"]["title"]
        == "Plugin"
    )
    token = plugin_locale.set("ja-JP")
    try:
        assert manager.plugin_text("example", "title") == "Plugin"
    finally:
        plugin_locale.reset(token)
    # 禁用不移除可读来源；卸载或代码来源移除才改变 source 集合。
    assert (await manager.get_messages("en-US"))[1] == revision
    manager.set_plugin_sources({})
    removed, second_revision = await manager.get_messages("en-US")
    assert second_revision != revision
    assert "plugins" not in removed
    assert manager.plugin_text("example", "title") == "plugins.example.title"
    assert cast(dict[str, str], removed["core"])["label"] == "Host"


@pytest.mark.asyncio
async def test_runtime_removal_preserves_settings(isolated_app_paths, monkeypatch):
    from app.core import plugin
    from app.plugin.errors import PluginPrecheckError
    from app.plugin.types import PluginCodeDrift

    config = isolated_app_paths
    registry = PluginRegistryCollection.build([PluginRecord])
    await registry.activate()
    monkeypatch.setattr(config, "plugin_registry", registry)
    manager = _PluginManager()
    monkeypatch.setattr(plugin, "Plugin", manager)
    uid = registry.add(
        PluginRecord,
        payload={
            "info": {
                "plugin_name": "uninstall_example",
                "package_name": "uninstall-example",
                "import_name": "uninstall_example",
                "source": "installed",
                "state": "disabled",
            }
        },
    )
    await registry.commit()
    record = registry[uid]
    settings = config.config_path / "plugins" / "uninstall_example.yaml"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text("saved: value\n", encoding="utf-8")
    assert uid in registry
    items = [{"action": "unload", "name": record.info.plugin_name, "uid": str(uid)}]
    with pytest.raises(PluginPrecheckError, match="不一致"):
        await manager._finish_removals(items)
    record.info.code_drift = PluginCodeDrift.PACKAGE_REMOVED
    await record.commit()
    second = registry.add(
        PluginRecord,
        payload={
            "info": {
                "plugin_name": "other",
                "package_name": "other",
                "import_name": "other",
                "source": "installed",
            }
        },
    )
    await registry.commit()
    with pytest.raises(PluginPrecheckError, match="不一致"):
        await manager._finish_removals(
            [*items, {"action": "unload", "name": "other", "uid": str(uid)}]
        )
    assert uid in registry and second in registry
    await manager._finish_removals(items)
    await manager._finish_removals(items)
    assert uid not in registry
    assert settings.read_text(encoding="utf-8") == "saved: value\n"


@pytest.mark.asyncio
async def test_direct_install_commands_cannot_change_running_environment():
    from app.config.core.manager import TriggerUnavailable

    assert not hasattr(PluginMeta, "on_install")
    assert not hasattr(PluginRecord, "on_uninstall")
    assert not hasattr(PluginRecord, "on_reload")
    record = PluginRecord.build()
    meta = PluginMeta.build()
    await record.activate()
    await meta.activate()
    for entry, field in (
        (meta, "install"),
        (record, "uninstall"),
        (record, "reload"),
    ):
        with pytest.raises(TriggerUnavailable, match="trigger_field_not_found"):
            config_manager.submit_trigger(entry, group="info", field=field, value=True)


@pytest.mark.asyncio
async def test_disabled_plugin_top_level_code_not_executed_on_startup(
    isolated_app_paths, monkeypatch, tmp_path
):
    """启动期在 load() 导入顶层模块前排除停用插件，确保停用插件顶层代码 0 执行。"""
    from app.plugin.runtime import discover

    config = isolated_app_paths
    sentinel = tmp_path / "imported.flag"
    site = tmp_path / "site"
    pkg = site / "disabled_probe"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text(
        f"from pathlib import Path\n"
        f"Path({str(sentinel)!r}).write_text('ran', encoding='utf-8')\n"
        "from auto_mas_core import BasePlugin\n"
        "class Probe(BasePlugin): pass\n"
        "PLUGIN = Probe\n",
        encoding="utf-8",
    )
    info = site / "disabled_probe-1.0.0.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(
        "Metadata-Version: 2.1\n"
        "Name: disabled-probe\n"
        "Version: 1.0.0\n"
        "Keywords: auto-mas-plugin,auto-mas-id:disabled_probe\n\n",
        encoding="utf-8",
    )
    (info / "top_level.txt").write_text("disabled_probe\n", encoding="utf-8")

    registry = PluginRegistryCollection.build([PluginRecord])
    catalog = ConfigCollection[PluginMeta].build([PluginMeta])
    await registry.activate()
    await catalog.activate()
    registry.add(
        PluginRecord,
        payload={
            "info": {
                "plugin_name": "disabled_probe",
                "package_name": "disabled-probe",
                "import_name": "disabled_probe",
                "source": "installed",
                "version": "1.0.0",
                "enabled": False,
                "auto_registered": False,
                "state": "enabled",
            }
        },
    )
    await registry.commit()
    monkeypatch.setattr(config, "plugin_registry", registry)
    monkeypatch.setattr(config, "plugin_catalog", catalog)
    monkeypatch.setattr(discover.site, "getsitepackages", lambda: [str(site)])
    monkeypatch.syspath_prepend(str(site))
    monkeypatch.syspath_prepend(
        str(config.source_path / "plugins" / "auto_mas_core" / "src")
    )

    manager = _PluginManager()
    try:
        await manager.initialize()
        record = registry.by_name("disabled_probe")
        assert record is not None
        assert not sentinel.exists()
        assert record._plugin_cls is None
        assert record.info.state == PluginState.DISABLED
    finally:
        await manager.shutdown()
        sys.modules.pop("disabled_probe", None)
