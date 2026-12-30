"""真实插件启用、共享文件隔离、专属设置 API 及实例撤销。"""

from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import Field, ValidationError

from app.api.plugin import router
from app.config import config_manager
from app.core import Config, Plugin
from app.models.config import PluginRecord, PluginRegistryCollection
from app.plugin.errors import PluginBusyError
from app.utils import io
from auto_mas_core import (
    ConfigCollection,
    ConfigGroup,
    PluginConfig,
    ScriptAdapterPlugin,
    ScriptEntry,
    ScriptTypeDecl,
    UserEntry,
    UserExpander,
    collection,
)


class Account(UserEntry):
    pass


class Alpha(ScriptEntry):
    users: ConfigCollection[Account] = collection(Account)


class Beta(ScriptEntry):
    users: ConfigCollection[Account] = collection(Account)


class Expander(UserExpander):
    pass


class Options(ConfigGroup):
    name: str = ""
    tags: list[str] = Field(default_factory=list)


class Settings(PluginConfig):
    info: Options = Field(default_factory=Options)


class WithSettings(ScriptAdapterPlugin):
    script_type_key = "alpha"
    config_class = Settings
    decl = ScriptTypeDecl(Alpha, Account, Expander)


class WithoutSettings(ScriptAdapterPlugin):
    script_type_key = "beta"
    decl = ScriptTypeDecl(Beta, Account, Expander)


@pytest_asyncio.fixture
async def plugins(isolated_app_paths, monkeypatch):
    path = isolated_app_paths.config_path / "scripts.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    a, b, c, user = (uuid4() for _ in range(4))
    document = {
        "order": [{"uid": str(uid), "type": name} for uid, name in
                  [(a, "Alpha"), (b, "Beta"), (c, "Missing")]],
        "data": {
            str(a): {"info": {"name": "old", "future": False}},
            str(b): {"users": {"order": [{"uid": str(user), "type": "Account"}],
                              "data": {str(user): {"info": {"future": None}}}}},
            str(c): {"private": {1: False, "1": None}},
        },
    }
    io.write_file(path, document)
    scripts = ConfigCollection.build(plugin_records=True, file=path)
    registry = PluginRegistryCollection.build()
    await registry.activate()
    monkeypatch.setattr(Config, "plugin_registry", registry)
    monkeypatch.setattr(Config, "ScriptConfig", scripts)
    monkeypatch.setattr(Config, "PlanConfig", ConfigCollection.build())
    records = []
    try:
        for name, cls in (("alpha", WithSettings), ("beta", WithoutSettings)):
            uid = registry.add(PluginRecord, payload={"info":{"plugin_name":name,"state":"disabled"}})
            await registry.commit()
            record = registry[uid]
            record._plugin_cls = cls
            await Plugin.enable(record)
            records.append(record)
        await scripts.activate()
        yield records, path, document, a, b, user
    finally:
        for record in reversed(records):
            if record._plugin is not None:
                await Plugin.disable(record)


@pytest.mark.asyncio
async def test_plugin_configs_isolate_shared_records_and_settings(plugins):
    (first, second), path, expected, a, b, user = plugins
    left, right = first._plugin.configs, second._plugin.configs
    original = path.read_bytes()
    await config_manager.flush()
    assert path.read_bytes() == original
    with pytest.raises(KeyError):
        right.settings
    for scope, foreign in ((left, b), (right, a)):
        with pytest.raises(KeyError):
            scope.get("script", foreign)
    script = left.get("script", a)
    account = right.get("script", b).child("users", user)
    assert not hasattr(script, "root") and not hasattr(account, "parent")
    with pytest.raises(KeyError):
        script.child("parent", b)
    with pytest.raises(ValidationError):
        await script.update({"info": {"name": "bad", "future": True}})
    assert script.snapshot()["info"]["name"] == "old"
    await script.update({"info": {"name": "alpha"}})
    await account.update({"info": {"name": "beta"}})
    await script.flush()
    expected["data"][str(a)]["info"]["name"] = "alpha"
    expected["data"][str(b)]["users"]["data"][str(user)]["info"]["name"] = "beta"
    assert io.read_dict_file(path) == expected

    settings = left.settings
    await settings.update({"info":{"tags":["first"]}})
    settings.snapshot()["info"]["tags"].append("detached")
    app = FastAPI()
    app.include_router(router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/api/plugin_config/update",
            json={"recordId":str(first.uid),"data":{"info":{"name":"from-api"}}})
        assert response.json()["code"] == 200, response.text
    await settings.flush()
    assert io.read_dict_file(path.parent/"plugins/alpha.yaml") == {"info":{"name":"from-api","tags":["first"]}}
    await Plugin.disable(first)
    with pytest.raises(PluginBusyError):
        await settings.update({"info":{"name":"late"}})
    await Plugin.enable(first)
    assert first._plugin.configs.settings.snapshot()["info"]["name"] == "from-api"
    with pytest.raises(PluginBusyError):
        settings.snapshot()
    assert io.read_dict_file(path) == expected


@pytest.mark.asyncio
async def test_plugin_configs_reject_stale_identity_and_abort_group(plugins):
    (first, second), path, expected, a, b, user = plugins
    scope = second._plugin.configs
    script = scope.get("script", b)
    account = script.child("users", user)
    with pytest.raises(ValidationError):
        async with scope.transaction():
            await script.update({"info": {"name": "abort"}})
            await account.update({"info": {"unknown": True}})
    await script.flush()
    assert io.read_dict_file(path) == expected

    users = Config.ScriptConfig[b].users
    users.remove(user)
    await users.commit()
    users.add(Account, uid=user)
    await users.commit()
    with pytest.raises(PluginBusyError):
        await account.update({"info": {"name":"stale"}})
    await script.child("users", user).update({"info":{"name":"new"}})
    await script.flush()
    assert io.read_dict_file(path)["data"][str(b)]["users"]["data"][str(user)]["info"]["name"] == "new"
