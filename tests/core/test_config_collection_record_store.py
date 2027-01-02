"""真实 ConfigCollection 接入 RecordStore 后的端到端物理隔离与迁移测试。"""

from __future__ import annotations

import json
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import Field

from app.config import ConfigCollection, ConfigEntry, ConfigGroup, config_manager
from app.core.config.migrations.pipeline import DocumentPipeline
from app.core.config.record_store import RecordStore
from app.plugin.runtime.solver_input import _read_dict_doc


class _InfoA(ConfigGroup):
    name: str = ""


class _EntryA(ConfigEntry):
    info: _InfoA = Field(default_factory=_InfoA)


class _InfoB(ConfigGroup):
    title: str = ""
    secret: str = ""


class _EntryB(ConfigEntry):
    info: _InfoB = Field(default_factory=_InfoB)


class _InfoC(ConfigGroup):
    name: str = ""


class _EntryC(ConfigEntry):
    info: _InfoC = Field(default_factory=_InfoC)


@pytest.mark.asyncio
async def test_config_collection_record_store_isolates_absent_and_migrates_on_return(
    tmp_path: Path,
):
    config_dir = tmp_path / "config"
    store = RecordStore(config_dir)
    uid_a, uid_b, uid_c = uuid4(), uuid4(), uuid4()

    store.write_record(
        "scripts",
        str(uid_a),
        plugin_id="plugin_a",
        type_name="_EntryA",
        data={"info": {"name": "A-old"}},
    )
    store.write_record(
        "scripts",
        str(uid_b),
        plugin_id="plugin_b",
        type_name="_EntryB",
        data={
            "info": {"legacy_title": "B-secret-title", "secret": "DPAPI::opaque"},
            "future_unknown": {"zero": 0, "flag": False},
        },
        schema_version=1,
    )
    store.write_record(
        "scripts",
        str(uid_c),
        plugin_id="plugin_c",
        type_name="_EntryC",
        data={"info": {"name": "C-old"}},
    )

    path_b = store.record_path("scripts", str(uid_b))
    bytes_b_before = path_b.read_bytes()
    mtime_b_before = path_b.stat().st_mtime_ns

    # 1. B 插件缺席（未登记 _EntryB）：只登记 A 和 C。
    col1 = ConfigCollection.build([_EntryA, _EntryC], file=config_dir / "scripts.yaml")
    col1.attach_record_store(
        store,
        "scripts",
        type_to_plugin={"_EntryA": "plugin_a", "_EntryC": "plugin_c"},
    )
    await col1.activate()

    assert set(col1.keys()) == {uid_a, uid_c}
    assert col1.unavailable_records == {uid_b: "_EntryB"}

    # 修改 A、重排 [C, A]、删除 C，然后 flush。
    col1[uid_a].info.name = "A-new"
    await col1[uid_a].commit()
    col1.set_order([uid_c, uid_a])
    await col1.commit()
    col1.remove(uid_c)
    await col1.commit()
    await config_manager.flush()

    # B 文件字节与时间戳必须分毫未动，且 C 文件已被显式移除。
    assert path_b.read_bytes() == bytes_b_before
    assert path_b.stat().st_mtime_ns == mtime_b_before
    assert not store.record_path("scripts", str(uid_c)).exists()
    assert store.list_uids("scripts") == [str(uid_b), str(uid_a)]

    # 旁路读取方 solver_input 也应透明读取新目录布局。
    solver_doc = _read_dict_doc(config_dir, "scripts.yaml")
    assert [item["uid"] for item in solver_doc["order"]] == [str(uid_b), str(uid_a)]
    assert solver_doc["data"][str(uid_a)]["info"]["name"] == "A-new"

    # 2. 放入一条未来版本记录（schema_version = 99），验证不崩、不覆盖。
    uid_future = uuid4()
    future_path = store.record_path("scripts", str(uid_future))
    future_raw = json.dumps(
        {
            "schema_version": 99,
            "uid": str(uid_future),
            "collection": "scripts",
            "plugin_id": "plugin_b",
            "type_name": "_EntryB",
            "data": {"from_future": True},
        }
    )
    future_path.write_text(future_raw, encoding="utf-8")

    # 3. B 插件恢复并附带 @add_step 接力迁移（无需手写版本号）。
    pipe_b = DocumentPipeline()

    @pipe_b.add_step
    def _v1_to_v2(doc: dict) -> dict:
        info = doc["data"]["info"]
        info["title"] = info.pop("legacy_title")
        return doc

    col2 = ConfigCollection.build([_EntryA, _EntryB], file=config_dir / "scripts.yaml")
    col2.attach_record_store(
        store,
        "scripts",
        migrations={"_EntryB": pipe_b},
        type_to_plugin={"_EntryA": "plugin_a", "_EntryB": "plugin_b"},
    )
    await col2.activate()

    assert set(col2.keys()) == {uid_a, uid_b}
    assert col2[uid_a].info.name == "A-new"
    assert col2[uid_b].info.title == "B-secret-title"
    assert col2[uid_b].info.secret == "DPAPI::opaque"
    assert col2.unavailable_records == {uid_future: "_EntryB"}
    assert future_path.read_text(encoding="utf-8") == future_raw
    assert json.loads(path_b.read_text(encoding="utf-8"))["schema_version"] == 2
