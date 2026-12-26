"""spawn_sub_agent 通用启动层测试。

验证子代理配置全继承父级(权限模式、run_mode、spinner、output_callback),
以及 wait=True/False 决定的 notify_parent/keep_alive 默认值。
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from uniclaw.agent import AgentStatus, MultiAgent
from uniclaw.config import AppConfig, Permissions, RunMode
from uniclaw.console.ui import TUISpinner
from uniclaw.tools.multi_agent.spawn import spawn_sub_agent


def _parent_config():
    """真实的 AppConfig(不是 MagicMock),因为 create_sub_config 有实体逻辑。"""
    from uniclaw.agent import AgentTask
    from uniclaw.tools.session.session import Session

    session = Session(root_dir="/tmp/proj")
    task = AgentTask(name="root", prompt="", session=session)
    task.event_queue = asyncio.Queue()
    config = AppConfig(
        current_agent=task,
        model_name=["m"],
        mini_model_name=["m"],
        permission_mode=Permissions.MANUAL,
        run_mode=RunMode.WEBUI,
        spinner=TUISpinner(),
        output_callback=lambda *a: None,
    )
    return config


def _mgr(started: AgentStatus = AgentStatus.RUNNING):
    """stub 掉真实启动,只记录 start_sub_agent 的入参。"""
    mgr = MagicMock()
    mgr.id2AgentTask = {}

    async def _start(user_message, config, **kwargs):
        task = config.current_agent
        task.status = started
        task.future = asyncio.get_running_loop().create_future()
        task.future.set_result(None)
        mgr.calls.append({"config": config, **kwargs})
        return task

    mgr.calls = []
    mgr.start_sub_agent = _start
    return mgr


def _patch_mgr(mgr):
    return patch.object(MultiAgent, "get_instance", classmethod(lambda cls: mgr))


# ── 前台协作子代理:行为与原来一致 ──────────────────────


@pytest.mark.asyncio
async def test_sync_child_inherits_display_and_permission():
    """同步子代理继承 run_mode/spinner/权限,并共享父事件队列。"""
    parent = _parent_config()
    mgr = _mgr()

    with _patch_mgr(mgr), patch(
        "uniclaw.tools.get_core_tools", new_callable=AsyncMock, return_value=[]
    ):
        await spawn_sub_agent(parent_config=parent, prompt="p", name="w", wait=True)

    cfg = mgr.calls[0]["config"]
    assert mgr.calls[0]["inherit_events"] is True
    assert mgr.calls[0]["notify_parent"] is False
    assert mgr.calls[0]["keep_alive"] is False
    assert cfg.run_mode == RunMode.WEBUI  # 前台:保留展示通道
    assert isinstance(cfg.spinner, TUISpinner)
    assert cfg.permission_mode == Permissions.MANUAL  # 未指定则继承父级


@pytest.mark.asyncio
async def test_async_child_notifies_parent():
    """异步子代理 notify_parent=True / keep_alive=True。"""
    mgr = _mgr()
    with _patch_mgr(mgr), patch(
        "uniclaw.tools.get_core_tools", new_callable=AsyncMock, return_value=[]
    ):
        await spawn_sub_agent(
            parent_config=_parent_config(), prompt="p", name="w", wait=False
        )

    assert mgr.calls[0]["notify_parent"] is True
    assert mgr.calls[0]["keep_alive"] is True
    assert mgr.calls[0]["inherit_events"] is False


@pytest.mark.asyncio
async def test_sub_config_inherits_everything_from_parent():
    """普通子代理全继承:权限模式、run_mode、spinner、output_callback 都不改写。"""
    parent = _parent_config()
    mgr = _mgr()

    with _patch_mgr(mgr), patch(
        "uniclaw.tools.get_core_tools", new_callable=AsyncMock, return_value=[]
    ):
        await spawn_sub_agent(
            parent_config=parent, prompt="p", name="bg", wait=False
        )

    cfg = mgr.calls[0]["config"]
    assert cfg.permission_mode == parent.permission_mode  # MANUAL 照样继承
    assert cfg.run_mode == parent.run_mode
    assert cfg.spinner is parent.spinner
    assert cfg.output_callback is parent.output_callback
    assert cfg.model_name == parent.model_name


# ── 工具注册表预热 ─────────────────────────────────────


@pytest.mark.asyncio
async def test_spawn_warms_tool_registry_before_resolving_whitelist():
    """白名单解析前必须预热注册表,否则空结果会被当成'不限制工具'。"""
    from uniclaw.tools.multi_agent.sub_agent import AgentDefinition

    calls = []

    async def _ensure():
        calls.append("ensure")

    mgr = _mgr()
    agent_def = AgentDefinition(name="x", tools=["Read"])

    with _patch_mgr(mgr), patch(
        "uniclaw.tools.multi_agent.spawn._ensure_tool_registry",
        side_effect=_ensure,
    ):
        await spawn_sub_agent(
            parent_config=_parent_config(),
            prompt="p",
            name="w",
            agent_def=agent_def,
        )

    assert calls == ["ensure"], "启动前必须预热工具注册表"
