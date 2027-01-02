"""一记录一文件隔离存储、一次性 YAML 导入、轻量 pluggy 宿主与 schema 漂移检测测试。"""

from __future__ import annotations

import json
from pathlib import Path
from uuid import uuid4

import pytest
import yaml
from pydantic import BaseModel

from app.core.config.migrations.pipeline import (
    DocumentPipeline,
    UnsupportedFutureVersionError,
)
from app.core.config.migrations.registry import get_data_spec
from app.core.config.record_store import (
    RecordStore,
    RecordStoreError,
    check_schema_drift,
    import_legacy_yaml_collections,
)
from app.core.plugin.lightweight_host import hookimpl, load_plugins


class _FakeEntryPoint:
    def __init__(self, name: str, loader) -> None:
        self.name = name
        self._loader = loader

    def load(self):
        return self._loader()


def test_history_db_is_registered_in_data_registry():
    spec = get_data_spec("history_database")
    assert spec.relative_path == "data/history.db"
    assert spec.category == "sqlite_db"


def test_legacy_yaml_import_preserves_order_unknown_fields_and_is_idempotent(
    tmp_path: Path,
):
    legacy_dir = tmp_path / "legacy_config"
    legacy_dir.mkdir()
    uid_a, uid_b, uid_c = str(uuid4()), str(uuid4()), str(uuid4())

    scripts_yaml = {
        "order": [
            {"uid": uid_a, "type": "MaaConfig"},
            {"uid": uid_b, "type": "GenshinConfig"},
            {"uid": uid_c, "type": "OtherConfig"},
        ],
        "data": {
            uid_a: {"Info": {"Name": "方舟主力"}, "FutureFlag": False},
            uid_b: {
                "Info": {"Name": "原神主力"},
                "Secret": "DPAPI::opaque-ciphertext",
                "UnknownBlock": {"nested": 0},
            },
            uid_c: {"Info": {"Name": "待删除项"}},
        },
    }
    (legacy_dir / "scripts.yaml").write_text(
        yaml.safe_dump(scripts_yaml, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    registry_yaml = {
        "order": [],
        "data": {
            str(uuid4()): {
                "Info": {"PluginName": "maa", "Enabled": True, "Version": "1.2.0"}
            },
            str(uuid4()): {
                "Info": {"PluginName": "genshin", "Enabled": False, "Version": "0.9.0"}
            },
        },
    }
    (legacy_dir / "plugin_registry.yaml").write_text(
        yaml.safe_dump(registry_yaml, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )

    store = RecordStore(tmp_path / "new_store")
    summary = import_legacy_yaml_collections(
        legacy_dir,
        store,
        type_to_plugin={
            "MaaConfig": "maa",
            "GenshinConfig": "genshin",
            "OtherConfig": "other",
        },
    )

    assert summary.imported_records == 3
    assert summary.skipped_existing == 0
    assert summary.imported_plugins == 2
    assert "scripts.yaml.legacy.bak" in summary.backed_up_files
    assert "plugin_registry.yaml.legacy.bak" in summary.backed_up_files
    assert store.list_uids("scripts") == [uid_a, uid_b, uid_c]
    assert store.disabled_plugin_ids() == {"genshin"}

    # 修改 A 后重复导入：不得覆盖已落盘的新记录。
    rec_a = store.read_record("scripts", uid_a)
    rec_a.data["Info"]["Name"] = "方舟改名"
    store.write_record(
        "scripts",
        uid_a,
        plugin_id="maa",
        type_name="MaaConfig",
        data=rec_a.data,
    )
    second = import_legacy_yaml_collections(legacy_dir, store)
    assert second.imported_records == 0
    assert second.skipped_existing == 3
    assert store.read_record("scripts", uid_a).data["Info"]["Name"] == "方舟改名"


def test_absent_plugin_record_stays_byte_identical_during_edit_reorder_and_delete(
    tmp_path: Path,
):
    store = RecordStore(tmp_path / "store")
    uid_a, uid_b, uid_c = "uid-a", "uid-b", "uid-c"

    store.write_record(
        "scripts", uid_a, plugin_id="maa", type_name="MaaConfig", data={"name": "A"}
    )
    store.write_record(
        "scripts",
        uid_b,
        plugin_id="genshin",
        type_name="GenshinConfig",
        data={
            "old_name": "B",
            "secret": "DPAPI::keep-me-verbatim",
            "future": {"zero": 0, "flag": False},
        },
    )
    store.write_record(
        "scripts", uid_c, plugin_id="other", type_name="OtherConfig", data={"name": "C"}
    )
    store.set_plugin_enabled("genshin", False)

    path_b = store.record_path("scripts", uid_b)
    bytes_b_before = path_b.read_bytes()
    mtime_b_before = path_b.stat().st_mtime_ns

    # 停用 B 期间：修改 A、把 C 排到 A 前、再删除 C。
    store.write_record(
        "scripts",
        uid_a,
        plugin_id="maa",
        type_name="MaaConfig",
        data={"name": "A-renamed"},
        caller_plugin_id="maa",
    )
    merged_order = store.set_visible_order("scripts", [uid_c, uid_a])
    assert merged_order == [uid_c, uid_b, uid_a]
    assert store.delete_record("scripts", uid_c, caller_plugin_id="other") is True
    assert store.list_uids("scripts") == [uid_b, uid_a]

    # B 的文件字节与时间戳必须分毫未动。
    assert path_b.read_bytes() == bytes_b_before
    assert path_b.stat().st_mtime_ns == mtime_b_before

    # 跨插件越权写或删必须直接拒绝。
    with pytest.raises(RecordStoreError, match="无权修改"):
        store.write_record(
            "scripts",
            uid_b,
            plugin_id="genshin",
            type_name="GenshinConfig",
            data={"hacked": True},
            caller_plugin_id="maa",
        )
    with pytest.raises(RecordStoreError, match="无权删除"):
        store.delete_record("scripts", uid_b, caller_plugin_id="maa")


def test_lightweight_host_skips_disabled_isolates_failures_and_runs_relay_migration(
    tmp_path: Path,
):
    store = RecordStore(tmp_path / "store")
    store.write_record(
        "scripts",
        "uid-b",
        plugin_id="genshin",
        type_name="GenshinConfig",
        data={"old_name": "B", "secret": "DPAPI::keep"},
        schema_version=1,
    )
    store.set_plugin_enabled("genshin", False)
    marker = tmp_path / "genshin-imported.marker"

    class MaaPlugin:
        @hookimpl
        def register_pages(self):
            return [{"path": "/plugin/maa", "title": "MAA"}]

        @hookimpl
        def register_adapters(self):
            return {"maa": object()}

    def load_genshin():
        # 停用期间不得执行此函数。
        marker.write_text("SHOULD_NOT_EXIST", encoding="utf-8")
        raise AssertionError("停用插件不应被导入")

    def load_broken_import():
        raise RuntimeError("import boom")

    class BrokenHookPlugin:
        @hookimpl
        def register_pages(self):
            raise ValueError("bad page manifest")

    # 1. B 停用，C 导入炸掉，D 钩子炸掉：只有 A 正常加载，B 零执行。
    _, report = load_plugins(
        disabled=store.disabled_plugin_ids(),
        entry_points=[
            _FakeEntryPoint("maa", lambda: MaaPlugin),
            _FakeEntryPoint("genshin", load_genshin),
            _FakeEntryPoint("broken_import", load_broken_import),
            _FakeEntryPoint("broken_hook", lambda: BrokenHookPlugin),
        ],
    )
    assert report.loaded == ("maa",)
    assert report.skipped_disabled == ("genshin",)
    assert "broken_import" in report.errors
    assert "broken_hook" in report.errors
    assert not marker.exists()
    assert len(report.pages) == 1 and report.pages[0]["path"] == "/plugin/maa"

    # 2. 重新启用 B 并附带 @add_step 接力迁移（零手写版本号）。
    genshin_pipeline = DocumentPipeline()

    @genshin_pipeline.add_step
    def v1_to_v2(doc: dict) -> dict:
        doc["data"]["name"] = doc["data"].pop("old_name")
        return doc

    class GenshinPlugin:
        @hookimpl
        def register_migrations(self):
            return {"GenshinConfig": genshin_pipeline}

    store.set_plugin_enabled("genshin", True)
    _, report2 = load_plugins(
        disabled=store.disabled_plugin_ids(),
        entry_points=[_FakeEntryPoint("genshin", lambda: GenshinPlugin)],
    )
    assert report2.loaded == ("genshin",)

    migrated = store.read_record(
        "scripts",
        "uid-b",
        pipeline=report2.migrations["GenshinConfig"],
        backup_dir=tmp_path / "backup",
    )
    assert migrated.schema_version == 2
    assert migrated.data == {"name": "B", "secret": "DPAPI::keep"}

    # 3. 未来版本必须拒写。
    future_path = store.record_path("scripts", "uid-future")
    future_path.write_text(
        json.dumps(
            {
                "schema_version": 99,
                "uid": "uid-future",
                "collection": "scripts",
                "plugin_id": "genshin",
                "type_name": "GenshinConfig",
                "data": {"new_field": True},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(UnsupportedFutureVersionError):
        store.read_record(
            "scripts", "uid-future", pipeline=report2.migrations["GenshinConfig"]
        )


def test_check_schema_drift_detects_breaking_change_until_add_step_is_registered(
    tmp_path: Path,
):
    class V1(BaseModel):
        name: str

    class V1WithOptional(BaseModel):
        name: str
        note: str = ""

    class V2Renamed(BaseModel):
        title: str
        note: str = ""

    snap = tmp_path / "demo.schema.json"
    snap.write_text(
        json.dumps({"version": 1, "schema": V1.model_json_schema()}),
        encoding="utf-8",
    )

    pipe = DocumentPipeline()

    # 新增可选字段（带默认值）：直接放行。
    ok, reason = check_schema_drift(
        snapshot_path=snap,
        current_schema=V1WithOptional.model_json_schema(),
        pipeline=pipe,
    )
    assert ok is True and reason == "compatible_addition"

    # 删除/改名字段但未追加 @add_step：自动拦截。
    ok, reason = check_schema_drift(
        snapshot_path=snap,
        current_schema=V2Renamed.model_json_schema(),
        pipeline=pipe,
    )
    assert ok is False and "删除字段 'name'" in reason

    # 追加 @add_step 后自动放行。
    @pipe.add_step
    def _v1_to_v2(doc: dict) -> dict:
        doc["data"]["title"] = doc["data"].pop("name")
        return doc

    ok, reason = check_schema_drift(
        snapshot_path=snap,
        current_schema=V2Renamed.model_json_schema(),
        pipeline=pipe,
    )
    assert ok is True and reason == "migrated"
