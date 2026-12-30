"""暂不可用配置记录访问时的 API 安全拦截回归测试。"""

from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import games as games_api
from app.api import plan as plan_api
from app.api import queue as queue_api
from app.api import scripts as scripts_api
from app.api import tool_config as tool_config_api
from app.config import ConfigCollection
from app.core import Config
from app.models.config import (
    GameEntry,
    GeneralConfig,
    PlanEntry,
    QueueConfig,
    ToolEntry,
)
from app.utils import io


@pytest.mark.asyncio
async def test_unavailable_records_return_explicit_error_instead_of_key_error(
    isolated_app_paths, monkeypatch
):
    """缺插件导致记录落在 unavailable_records 时，games/plan/tool_config/scripts 返回明确错误而非 KeyError。"""
    game_uid, plan_uid, tool_uid, script_uid = (uuid4() for _ in range(4))
    io.write_file(
        isolated_app_paths.config_path / "games.yaml",
        {
            "order": [{"uid": str(game_uid), "type": "MissingGame"}],
            "data": {str(game_uid): {}},
        },
    )
    io.write_file(
        isolated_app_paths.config_path / "plans.yaml",
        {
            "order": [{"uid": str(plan_uid), "type": "MissingPlan"}],
            "data": {str(plan_uid): {}},
        },
    )
    io.write_file(
        isolated_app_paths.config_path / "plugin_tools.yaml",
        {
            "order": [{"uid": str(tool_uid), "type": "MissingTool"}],
            "data": {str(tool_uid): {}},
        },
    )
    io.write_file(
        isolated_app_paths.config_path / "scripts.yaml",
        {
            "order": [{"uid": str(script_uid), "type": "MissingScript"}],
            "data": {str(script_uid): {}},
        },
    )

    games = ConfigCollection[GameEntry].build(
        [GameEntry],
        file=isolated_app_paths.config_path / "games.yaml",
        plugin_records=True,
    )
    plans = ConfigCollection[PlanEntry].build(
        [PlanEntry],
        file=isolated_app_paths.config_path / "plans.yaml",
        plugin_records=True,
    )
    tools = ConfigCollection[ToolEntry].build(
        [ToolEntry],
        file=isolated_app_paths.config_path / "plugin_tools.yaml",
        plugin_records=True,
    )
    scripts = ConfigCollection.build(
        [GeneralConfig],
        file=isolated_app_paths.config_path / "scripts.yaml",
        plugin_records=True,
    )
    queues = ConfigCollection[QueueConfig].build([QueueConfig])
    for col in (games, plans, tools, scripts, queues):
        await col.activate()

    monkeypatch.setattr(Config, "GameConfig", games)
    monkeypatch.setattr(Config, "PlanConfig", plans)
    monkeypatch.setattr(Config, "ToolConfig", tools)
    monkeypatch.setattr(Config, "ScriptConfig", scripts)
    monkeypatch.setattr(Config, "QueueConfig", queues)

    app = FastAPI()
    for router in (
        games_api.router,
        plan_api.router,
        tool_config_api.router,
        scripts_api.router,
        queue_api.router,
    ):
        app.include_router(router)

    with TestClient(app) as client:
        for path, body in (
            ("/api/games/get", {"gameId": str(game_uid)}),
            ("/api/games/delete", {"gameId": str(game_uid)}),
            ("/api/games/binding/options", {"scriptId": str(script_uid)}),
            ("/api/plan/get", {"planId": str(plan_uid)}),
            ("/api/plan/update", {"planId": str(plan_uid), "data": {}}),
            ("/api/scripts/get", {"scriptId": str(script_uid)}),
            ("/api/scripts/update", {"scriptId": str(script_uid), "data": {}}),
            ("/api/scripts/user/get", {"scriptId": str(script_uid)}),
        ):
            payload = client.post(path, json=body).json()
            assert payload["code"] == 409, (path, payload)
            assert "暂不可用" in payload["message"], (path, payload)

        tool_resp = client.post(
            "/api/tool_config/get", json={"configUid": str(tool_uid)}
        )
        assert tool_resp.status_code == 409
        assert "暂不可用" in tool_resp.json()["detail"]

        missing_queue = str(uuid4())
        queue_resp = client.post(
            "/api/queue/update", json={"queueId": missing_queue, "data": {}}
        ).json()
        assert queue_resp["code"] == 404
