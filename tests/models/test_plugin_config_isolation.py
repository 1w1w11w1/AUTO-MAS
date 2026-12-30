"""混装集合从磁盘读取、重排、保存、再次挂载。"""

from copy import deepcopy
from typing import Annotated, Self
from uuid import uuid4

import pytest
from pydantic import Field, field_validator, model_serializer, model_validator

from app.config import (
    ConfigAggregateError,
    ConfigCollection,
    ConfigEntry,
    ConfigGroup,
    collection,
    config_manager,
    legacy,
)
from app.models.config import QueueItem
from app.models.config.plugin import PluginConfig
from app.utils import io


class Settings(ConfigGroup):
    name: str = ""
    credential: str = ""


class Account(ConfigEntry):
    info: Settings = Field(default_factory=Settings)


class Available(ConfigEntry):
    users: ConfigCollection[Account] = collection(Account)
    info: Settings = Field(default_factory=Settings)


class Missing(Available):
    pass


@pytest.mark.asyncio
@pytest.mark.parametrize("defect", ["field", "nested", "null"])
async def test_invalid_record_does_not_block_healthy_siblings(tmp_path, defect):
    nested = defect == "nested"
    path = tmp_path / "scripts.yaml"
    a, b, c, child = (uuid4() for _ in range(4))
    invalid = {"info": {"name": ["secret_value"]}}
    broken = (
        {
            "users": {
                "order": [{"uid": str(child), "type": "Account"}],
                "data": {str(child): invalid},
            }
        }
        if nested
        else invalid
    )
    document = {
        "order": [{"uid": str(uid), "type": "Available"} for uid in (a, b, c)],
        "data": {str(a): {}, str(b): broken, str(c): {}},
    }
    if defect == "null":
        document["data"][str(b)] = None
    io.write_file(path, document)
    scripts = ConfigCollection.build([Available], plugin_records=True, file=path)
    await scripts.activate(fast_init=True)
    assert list(scripts.keys()) == [a, c]
    assert scripts.contains_record(b) and scripts.get(b) is None
    record = dict(scripts.unavailable_records())[b]
    assert record.error_type and "secret_value" not in record.reason
    for uid, name in ((a, "first"), (c, "third")):
        scripts[uid].info.name = name
        await scripts[uid].commit()
        document["data"][str(uid)] = {"info": {"name": name}}
    await config_manager.flush()
    assert io.read_dict_file(path) == document
    config_manager.unregister_root(scripts)
    document["data"][str(b)] = broken
    invalid["info"]["name"] = "repaired"
    io.write_file(path, document)
    restored = ConfigCollection.build([Available], plugin_records=True, file=path)
    await restored.activate()
    assert list(restored.keys()) == [a, b, c]
    assert (restored[b].users[child] if nested else restored[b]).info.name == "repaired"


@pytest.mark.asyncio
@pytest.mark.parametrize("defect", ["duplicate", "orphan", "missing"])
async def test_ambiguous_document_cannot_be_saved(tmp_path, defect):
    path = tmp_path / "scripts.yaml"
    uid = str(uuid4())
    index = {"uid": uid, "type": "Available"}
    io.write_file(
        path,
        {
            "order": {"duplicate": [index, index], "orphan": [], "missing": [index]}[
                defect
            ],
            "data": {} if defect == "missing" else {uid: {}},
        },
    )
    original = path.read_bytes()
    scripts = ConfigCollection.build([Available], plugin_records=True, file=path)
    with pytest.raises(ConfigAggregateError):
        await scripts.activate()
    await config_manager.flush()
    assert path.read_bytes() == original


class LinkedFields(ConfigGroup):
    name: str = ""
    label: str = ""
    untouched: bool = False

    @field_validator("name")
    @classmethod
    def check_name(cls, value: str) -> str:
        if value == "invalid":
            raise ValueError("名称不合法")
        return value


class LinkedEntry(ConfigEntry):
    info: LinkedFields = Field(default_factory=LinkedFields)
    users: Annotated[ConfigCollection[Account], legacy(group="", name="Users")] = (
        collection(Account)
    )


@pytest.mark.asyncio
async def test_linked_edit_does_not_materialize_legacy_collection(tmp_path):
    path = tmp_path / "scripts.yaml"
    uid, child = uuid4(), uuid4()
    document = {
        "order": [{"uid": str(uid), "type": "LinkedEntry"}],
        "data": {
            str(uid): {
                "Users": {
                    "order": [{"uid": str(child), "type": "Account"}],
                    "data": {str(child): {"info": {"future": False}}},
                }
            }
        },
    }
    io.write_file(path, document)
    scripts = ConfigCollection.build([LinkedEntry], plugin_records=True, file=path)
    await scripts.activate()
    entry = scripts[uid]
    async with config_manager.transaction():
        entry.info.name = "invalid"
        with pytest.raises(ConfigAggregateError):
            await entry.commit()
        assert entry.info.name == entry.info.label == ""
    await config_manager.flush()
    assert io.read_dict_file(path) == document
    async with config_manager.transaction():
        entry.info.name = "edited"
        entry.info.label = "EDITED"
        await entry.commit()
    assert entry.info.label == "EDITED"
    await config_manager.flush()
    document["data"][str(uid)]["info"] = {"name": "edited", "label": "EDITED"}
    assert io.read_dict_file(path) == document
    account = scripts[uid].users[child]
    account.info.name = "account"
    await account.commit()
    await config_manager.flush()
    document["data"][str(uid)]["Users"]["data"][str(child)]["info"]["name"] = "account"
    assert io.read_dict_file(path) == document


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["read", "rename", "reorder"])
async def test_plugin_document_only_changes_requested_paths(tmp_path, operation):
    path = tmp_path / "scripts.yaml"
    a, b, c = (uuid4() for _ in range(3))
    document = {
        "order": [
            {"uid": str(uid), "type": kind}
            for uid, kind in [(a, "Available"), (b, "Missing"), (c, "Available")]
        ],
        "data": {
            str(a): {"info": {"future": False}},
            str(b): {"extra": {1: False, "1": None}},
            str(c): {},
        },
    }
    io.write_file(path, document)
    original = path.read_bytes()
    expected = deepcopy(document)
    scripts = ConfigCollection.build([Available], plugin_records=True, file=path)
    await scripts.activate()
    if operation == "rename":
        scripts[a].info.name = "edited"
        await scripts[a].commit()
        expected["data"][str(a)]["info"]["name"] = "edited"
    elif operation == "reorder":
        scripts.set_order([c, a])
        await scripts.commit()
        expected["order"].reverse()

    written = set()
    await config_manager.flush(written=written)
    assert io.read_dict_file(path) == expected
    if operation == "read":
        assert path not in written
        assert path.read_bytes() == original
    config_manager.unregister_root(scripts)
    restored = ConfigCollection.build([Available], plugin_records=True, file=path)
    await restored.activate()
    assert list(restored.keys()) == ([c, a] if operation == "reorder" else [a, c])
    assert restored[a].info.name == ("edited" if operation == "rename" else "")
    await config_manager.flush()
    assert io.read_dict_file(path) == expected


@pytest.mark.asyncio
async def test_missing_plugin_round_trip(tmp_path, monkeypatch):
    path = tmp_path / "scripts.yaml"
    a, b, c = (uuid4() for _ in range(3))
    raw = {
        "info": {"name": "B", "credential": "opaque:ciphertext"},
        "extra": {1: False, "1": None},
    }
    document = {
        "order": [
            {"uid": str(uid), "type": kind}
            for uid, kind in [(a, "Available"), (b, "Missing"), (c, "Available")]
        ],
        "data": {
            str(a): {"info": {"future": False}, "opaque": {"v": 0}},
            str(b): raw,
            str(c): {},
        },
    }
    io.write_file(path, document)
    scripts = ConfigCollection.build([Available], plugin_records=True, file=path)
    monkeypatch.setitem(config_manager._collections, "ScriptConfig", scripts)
    await scripts.activate()
    assert list(scripts.keys()) == [a, c]
    assert str(b) not in str(scripts.model_dump())
    queue = ConfigCollection.build([QueueItem], file=tmp_path / "queues.yaml")
    await queue.activate()
    item = queue.add(QueueItem, payload={"Info": {"ScriptId": str(b)}})
    await queue.commit()
    assert str(queue[item].Info.ScriptId) == str(b)
    with pytest.raises(ConfigAggregateError, match="uid 已存在"):
        async with config_manager.transaction():
            scripts.add(Available, uid=b)
            await scripts.commit()
    scripts[a].info.name = "changed"
    await scripts[a].commit()
    scripts.set_order([c, a])
    await scripts.commit()
    await config_manager.flush()
    saved = io.read_dict_file(path)
    assert saved["order"] == document["order"][::-1]
    assert saved["data"][str(b)] == raw
    assert saved["data"][str(a)]["info"]["name"] == "changed"
    assert saved["data"][str(a)]["info"]["future"] is False
    assert saved["data"][str(a)]["opaque"] == {"v": 0}
    assert io.read_dict_file(tmp_path / "queues.yaml")["data"][str(item)]["Info"][
        "ScriptId"
    ] == str(b)
    with pytest.raises(ValueError, match="明文"):
        await config_manager.export(tmp_path / "export")
    config_manager.unregister_root(scripts)
    restored = ConfigCollection.build(
        [Available, Missing], plugin_records=True, file=path
    )
    await restored.activate()
    assert restored[b].info.credential == raw["info"]["credential"]


@pytest.mark.asyncio
async def test_nested_unknown_fields_and_explicit_delete_survive_rollback(tmp_path):
    path = tmp_path / "scripts.yaml"
    script, kept, removed = (uuid4() for _ in range(3))
    users = {
        "order": [{"uid": str(uid), "type": "Account"} for uid in (kept, removed)],
        "data": {
            str(uid): {"info": {"name": "original", "future": False}}
            for uid in (kept, removed)
        },
    }
    io.write_file(
        path,
        {
            "order": [{"uid": str(script), "type": "Available"}],
            "data": {str(script): {"users": users}},
        },
    )
    scripts = ConfigCollection.build([Available], plugin_records=True, file=path)
    await scripts.activate()
    accounts = scripts[script].users
    with pytest.raises(RuntimeError, match="abort"):
        async with config_manager.transaction():
            accounts.remove(kept)
            await accounts.commit()
            raise RuntimeError("abort")
    with pytest.raises(RuntimeError, match="abort"):
        async with config_manager.transaction():
            accounts[kept].info.credential = "discard"
            await accounts[kept].commit()
            raise RuntimeError("abort")
    accounts[kept].info.name = "edited"
    await accounts[kept].commit()
    accounts.remove(removed)
    await accounts.commit()
    await config_manager.flush()
    data = io.read_dict_file(path)["data"][str(script)]["users"]["data"]
    assert list(data) == [str(kept)]
    assert data[str(kept)] == {"info": {"name": "edited", "future": False}}


@pytest.mark.asyncio
async def test_disable_only_changes_next_start(tmp_path):
    from app.core.plugin.manager import _PluginManager
    from app.models.config.plugin import PluginRecord
    from app.plugin.types import PluginState

    path = tmp_path / "registry.yaml"
    records = ConfigCollection.build([PluginRecord], file=path)
    await records.activate()
    uid = records.add(
        PluginRecord,
        payload={
            "info": {"plugin_name": "sample", "enabled": True, "state": "enabled"}
        },
    )
    await records.commit()
    manager = _PluginManager()
    record = records[uid]
    for target in (False, True):
        await manager.set_enabled_on_restart(record, target)
        assert record.info.state == PluginState.ENABLED
        assert io.read_dict_file(path)["data"][str(uid)]["info"]["enabled"] is target


@pytest.mark.asyncio
async def test_delete_visible_preserves_unavailable_order_and_appends_new(tmp_path):
    path = tmp_path / "scripts.yaml"
    a, b, c = (uuid4() for _ in range(3))
    document = {
        "order": [
            {"uid": str(a), "type": "Available"},
            {"uid": str(b), "type": "Missing"},
            {"uid": str(c), "type": "Available"},
        ],
        "data": {
            str(a): {"info": {"name": "A"}},
            str(b): {"info": {"name": "B"}},
            str(c): {"info": {"name": "C"}},
        },
    }
    io.write_file(path, document)
    scripts = ConfigCollection.build([Available], plugin_records=True, file=path)
    await scripts.activate()

    scripts.remove(a)
    await scripts.commit()
    await config_manager.flush()
    saved = io.read_dict_file(path)
    assert [row["uid"] for row in saved["order"]] == [str(b), str(c)]
    assert str(a) not in saved["data"]
    assert saved["data"][str(b)] == {"info": {"name": "B"}}

    d = scripts.add(Available, payload={"info": {"name": "D"}})
    await scripts.commit()
    await config_manager.flush()
    saved = io.read_dict_file(path)
    assert [row["uid"] for row in saved["order"]] == [str(b), str(c), str(d)]
    assert saved["data"][str(b)] == {"info": {"name": "B"}}


@pytest.mark.asyncio
async def test_contains_record_rejects_malformed_uuid_string(tmp_path):
    path = tmp_path / "scripts.yaml"
    scripts = ConfigCollection.build([Available], plugin_records=True, file=path)
    await scripts.activate()
    assert not scripts.contains_record("not-a-uuid")
    assert not scripts.contains_record("")


@pytest.mark.asyncio
async def test_game_device_identity_survives_parent_edit_and_restore(tmp_path):
    from app.models.config.game import GameDeviceEntry, GameEntry

    path = tmp_path / "games.yaml"
    game, device = uuid4(), uuid4()
    marker = {"info": {"index": "7", "tombstone": True}}
    devices = {
        "order": [{"uid": str(device), "type": "GameDeviceEntry"}],
        "data": {str(device): marker},
    }
    io.write_file(
        path,
        {
            "order": [{"uid": str(game), "type": "GameEntry"}],
            "data": {str(game): {"info": {"name": "before"}, "devices": devices}},
        },
    )
    games = ConfigCollection.build([GameEntry], plugin_records=True, file=path)
    await games.activate()
    games[game].info.name = "after"
    await games[game].commit()
    await config_manager.flush()
    assert io.read_dict_file(path)["data"][str(game)]["devices"] == devices

    config_manager.unregister_root(games)
    games = ConfigCollection.build([GameEntry], plugin_records=True, file=path)
    await games.activate()
    targets = games[game].devices
    assert (
        targets.add(
            GameDeviceEntry, payload={"info": {"index": "7", "name": "private"}}
        )
        == device
    )
    await targets.commit()
    await config_manager.flush()
    saved = io.read_dict_file(path)["data"][str(game)]["devices"]
    assert saved["data"][str(device)]["info"]["name"] == "private"
    targets.remove(device)
    await targets.commit()
    await config_manager.flush()
    assert io.read_dict_file(path)["data"][str(game)]["devices"] == devices


@pytest.mark.asyncio
async def test_recreated_record_never_inherits_deleted_credentials(tmp_path):
    path = tmp_path / "scripts.yaml"
    uid = uuid4()
    io.write_file(
        path,
        {
            "order": [{"uid": str(uid), "type": "Available"}],
            "data": {
                str(uid): {
                    "info": {"name": "old", "credential": "old-secret", "unknown": True}
                }
            },
        },
    )
    scripts = ConfigCollection.build([Available], plugin_records=True, file=path)
    await scripts.activate()
    scripts.remove(uid)
    await scripts.commit()
    await config_manager.flush()
    assert io.read_dict_file(path)["data"] == {}
    scripts.add(Available, uid=uid, payload={"info": {"name": "new"}})
    await scripts.commit()
    await config_manager.flush()
    assert io.read_dict_file(path)["data"][str(uid)]["info"] == {
        "name": "new",
        "credential": "",
    }
    config_manager.unregister_root(scripts)
    restored = ConfigCollection.build([Available], plugin_records=True, file=path)
    await restored.activate()
    assert restored[uid].info.name == "new"
    assert restored[uid].info.credential == ""


@pytest.mark.asyncio
async def test_rejected_field_batch_leaves_no_partial_edit(tmp_path):
    path = tmp_path / "scripts.yaml"
    scripts = ConfigCollection.build([LinkedEntry], plugin_records=True, file=path)
    await scripts.activate()
    uid = scripts.add(LinkedEntry)
    await scripts.commit()
    await config_manager.flush()
    before = path.read_bytes()
    entry = scripts[uid]
    entry.info.label = "must-not-persist"
    entry.info.name = "invalid"
    with pytest.raises(ConfigAggregateError):
        await entry.commit()
    assert entry.info.label == entry.info.name == ""
    await config_manager.flush()
    assert path.read_bytes() == before


@pytest.mark.asyncio
async def test_external_edit_blocks_overwrite_until_baseline_restored(tmp_path):
    path = tmp_path / "scripts.yaml"
    scripts = ConfigCollection.build([Available], plugin_records=True, file=path)
    await scripts.activate()
    uid = scripts.add(Available, payload={"info": {"name": "first"}})
    await scripts.commit()
    await config_manager.flush()
    original = path.read_bytes()
    changed = io.read_dict_file(path)
    changed["data"][str(uid)]["future"] = False
    io.write_file(path, changed)
    scripts[uid].info.name = "second"
    await scripts[uid].commit()
    with pytest.raises(ConfigAggregateError, match="ConfigFileConflict"):
        await config_manager.flush()
    assert io.read_dict_file(path) == changed
    assert not config_manager.is_persisted(scripts)
    path.write_bytes(original)
    await config_manager.flush()
    assert io.read_dict_file(path)["data"][str(uid)]["info"]["name"] == "second"
    assert config_manager.is_persisted(scripts)


@pytest.mark.asyncio
async def test_unregistered_type_keeps_queue_reference_and_raw_data(
    tmp_path, monkeypatch
):
    path = tmp_path / "scripts.yaml"
    a, b = uuid4(), uuid4()
    raw = {"info": {"name": "B", "unknown": False}}
    io.write_file(
        path,
        {
            "order": [
                {"uid": str(a), "type": "Available"},
                {"uid": str(b), "type": "Missing"},
            ],
            "data": {str(a): {}, str(b): raw},
        },
    )
    scripts = ConfigCollection.build(
        [Available, Missing], plugin_records=True, file=path
    )
    monkeypatch.setitem(config_manager._collections, "ScriptConfig", scripts)
    await scripts.activate()
    queue = ConfigCollection.build([QueueItem], file=tmp_path / "queues.yaml")
    await queue.activate()
    item = queue.add(QueueItem, payload={"Info": {"ScriptId": str(b)}})
    await queue.commit()

    scripts.remove_type(Missing)
    await scripts.commit()
    scripts[a].info.name = "changed"
    await scripts[a].commit()
    await config_manager.flush()
    assert b not in scripts and scripts.contains_record(b)
    assert str(queue[item].Info.ScriptId) == str(b)
    assert io.read_dict_file(path)["data"][str(b)] == raw


@pytest.mark.asyncio
async def test_nested_edits_publish_only_the_successful_transaction(tmp_path):
    path = tmp_path / "scripts.yaml"
    scripts = ConfigCollection.build([Available], plugin_records=True, file=path)
    await scripts.activate()
    async with config_manager.transaction():
        uid = scripts.add(Available)
        await scripts.commit()
        users = scripts[uid].users
        first = users.add(Account, payload={"info": {"name": "first"}})
        second = users.add(Account, payload={"info": {"name": "second"}})
        await users.commit()
        with pytest.raises(RuntimeError, match="cancel"):
            async with config_manager.transaction(new_boundary=True):
                users.remove(first)
                await users.commit()
                raise RuntimeError("cancel")
        users.set_order([second, first])
        await users.commit()
        users[second].info.name = "edited"
        await users[second].commit()
    await config_manager.flush()
    config_manager.unregister_root(scripts)
    restored = ConfigCollection.build([Available], plugin_records=True, file=path)
    await restored.activate()
    assert [u.info.name for u in restored[uid].users.values()] == ["edited", "first"]


class PluginSettings(PluginConfig):
    info: Settings = Field(default_factory=Settings)
    users: ConfigCollection[Account] = collection(Account)


@pytest.mark.asyncio
async def test_plugin_settings_only_write_explicit_fields(tmp_path):
    """独立根与账号的默认值、未知字段和已提交但未落盘的变化互不覆盖。"""
    path = tmp_path / "plugin.yaml"
    uid = uuid4()
    account = {"info": {"name": "old", "future": False}}
    document = {
        "opaque": {1: False, "1": None},
        "info": {"name": "old", "future": False},
        "users": {
            "order": [{"uid": str(uid), "type": "Account"}],
            "data": {str(uid): account},
        },
    }
    io.write_file(path, document)
    original = path.read_bytes()
    root = PluginSettings.build(file=path)
    await root.activate()
    await config_manager.flush()
    assert path.read_bytes() == original

    root.info.name = "plugin"
    await root.commit()
    root.users[uid].info.name = "account"
    await root.users[uid].commit()
    document["info"]["name"] = "plugin"
    account["info"]["name"] = "account"
    assert await root.to_dict() == document
    await config_manager.flush()
    assert io.read_dict_file(path) == document
    config_manager.unregister_root(root)
    restored = PluginSettings.build(file=path)
    await restored.activate()
    assert restored.info.name == "plugin"
    assert restored.users[uid].info.name == "account"
    await config_manager.flush()
    assert io.read_dict_file(path) == document


@pytest.mark.asyncio
async def test_failed_save_replays_committed_operations_once(tmp_path, monkeypatch):
    """写盘失败后继续编辑，删建同 UUID 不复活旧凭据，也不重复插入。"""
    path = tmp_path / "plugin.yaml"
    io.write_file(path, {"future": False})
    root = PluginSettings.build(file=path)
    await root.activate()
    uid = root.users.add(Account, payload={"info": {"credential": "old"}})
    await root.users.commit()
    root.users.remove(uid)
    await root.users.commit()
    root.users.add(Account, uid=uid)
    await root.users.commit()

    def fail(path, data):
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(io, "atomic_write", fail)
        with pytest.raises(ConfigAggregateError, match="OSError"):
            await config_manager.flush()
        assert io.read_dict_file(path) == {"future": False}

    root.users[uid].info.name = "edited"
    await root.users[uid].commit()
    await config_manager.flush()
    assert io.read_dict_file(path) == {
        "future": False,
        "users": {
            "order": [{"uid": str(uid), "type": "Account"}],
            "data": {str(uid): {"info": {"name": "edited", "credential": ""}}},
        },
    }


@pytest.mark.asyncio
async def test_plugin_serializer_cannot_expand_write_scope(tmp_path):
    class BroadSerializer(Settings):
        @model_serializer(mode="wrap")
        def serialize(self, handler):
            return {**handler(self), "credential": "unrequested"}

    class UnsafeSettings(PluginConfig):
        info: BroadSerializer = Field(default_factory=BroadSerializer)

    path = tmp_path / "settings.yaml"
    io.write_file(path, {"info": {"name": "old", "credential": "saved"}})
    original = path.read_bytes()
    root = UnsafeSettings.build(file=path)
    await root.activate()
    root.info.name = "edited"
    with pytest.raises(ConfigAggregateError, match="未提交的字段"):
        await root.commit()
    assert root.info.name == "old"
    await config_manager.flush()
    assert path.read_bytes() == original


def test_config_models_reject_after_model_validator():
    """ConfigGroup 与 ConfigEntry 在类定义阶段直接拒绝 @model_validator(mode='after')，允许 mode='before'。"""
    with pytest.raises(TypeError, match="mode='after'"):

        class BadGroup(ConfigGroup):
            value: int = 0

            @model_validator(mode="after")
            def check(self) -> Self:
                return self

    with pytest.raises(TypeError, match="mode='after'"):

        class BadEntry(ConfigEntry):
            info: Settings = Field(default_factory=Settings)

            @model_validator(mode="after")
            def check(self) -> Self:
                return self

    class GoodGroup(ConfigGroup):
        value: str = ""

        @model_validator(mode="before")
        @classmethod
        def normalize(cls, data: object) -> object:
            return data

    assert GoodGroup().value == ""


@pytest.mark.asyncio
async def test_single_field_validation_failure_leaves_zero_dirty_state_and_zero_signals(
    tmp_path,
):
    path = tmp_path / "single-fail.yaml"
    entry = LinkedEntry.build(file=path)
    await entry.activate()
    await config_manager.flush()
    before = path.read_bytes()
    seen: list[tuple[str, str, object]] = []

    def on_set(sender, event):
        seen.append((event.group, event.field, event.value))

    entry.connect(on_set, kind="set")

    entry.info.name = "invalid"
    with pytest.raises(ConfigAggregateError, match="名称不合法"):
        await entry.commit()
    assert entry.info.name == ""
    assert seen == []
    await config_manager.flush()
    assert path.read_bytes() == before
