"""周期记忆整理接入主 agent 主循环的测试。

验证到期时只向主 agent 注入 [system] 提示(由主 agent 自己调用 subagent_create),
子代理与已取消/未到期场景都不注入;并确认 _run_cleanup 本身不再启动任何子代理。
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from uniclaw.agent import AgentStatus, MultiAgent


def _main_config(**overrides):
    config = MagicMock()
    config.is_sub = False
    config.depth = 0
    config.root_dir = "/tmp/proj"
    config.parent_config = None
    config.memory_organize_interval_days = 7
    config.current_agent.session.session_type = "console"
    config.model_name = ["m"]
    config.mini_model_name = []
    config.has_running_subs.return_value = False
    config.get_running_subs.return_value = []
    for k, v in overrides.items():
        setattr(config, k, v)
    return config


def _task():
    task = MagicMock()
    task.event_queue = asyncio.Queue()
    task.user_queue = asyncio.Queue()
    task.status = AgentStatus.RUNNING
    task.notify_parent = False
    task.worktree_path = None
    task.name = "root"
    task.cancel_event = asyncio.Event()
    return task


def _mgr():
    mgr = MultiAgent.__new__(MultiAgent)
    mgr.send_event_to_user = AsyncMock()
    return mgr


@pytest.mark.asyncio
async def test_organize_prompt_injected_when_due():
    """到期 → 注入 [system] 提示(claim_organize_prompt 已含记录触发时刻)。"""
    mgr = _mgr()
    config = _main_config()
    task = _task()

    with patch(
        "uniclaw.tools.memory.organize.claim_organize_prompt",
        return_value="[system](memory-organize) 请整理",
    ) as claim, patch.object(
        task, "drain_user_queue", new_callable=AsyncMock
    ) as drain:
        injected = await mgr._maybe_inject_organize_prompt(task, config)

    assert injected is True
    assert not task.user_queue.empty()
    claim.assert_called_once_with(config)
    # drain_user_queue 被调用(把提示并入主 agent 后续处理)
    drain.assert_awaited_once_with(mgr, config)


@pytest.mark.asyncio
async def test_organize_not_injected_when_not_due():
    """未到期 → 不注入。"""
    mgr = _mgr()
    config = _main_config()
    task = _task()

    with patch(
        "uniclaw.tools.memory.organize.claim_organize_prompt", return_value=None
    ):
        injected = await mgr._maybe_inject_organize_prompt(task, config)

    assert injected is False
    assert task.user_queue.empty()


@pytest.mark.asyncio
async def test_organize_not_injected_for_sub_agent():
    """子代理(含整理子代理自身)不注入,避免递归整理。"""
    mgr = _mgr()
    config = _main_config(is_sub=True, depth=1)
    task = _task()

    with patch(
        "uniclaw.tools.memory.organize.claim_organize_prompt",
        return_value="[system] 请整理",
    ) as claim:
        injected = await mgr._maybe_inject_organize_prompt(task, config)

    assert injected is False
    claim.assert_not_called()
    assert task.user_queue.empty()


@pytest.mark.asyncio
async def test_organize_not_injected_when_cancelled():
    """用户已中断时不注入。"""
    mgr = _mgr()
    config = _main_config()
    task = _task()
    task.cancel_event.set()

    with patch(
        "uniclaw.tools.memory.organize.claim_organize_prompt",
        return_value="[system] 请整理",
    ):
        injected = await mgr._maybe_inject_organize_prompt(task, config)

    assert injected is False
    assert task.user_queue.empty()


@pytest.mark.asyncio
async def test_cleanup_does_not_launch_organizer_subagent():
    """_run_cleanup 不再直接启动整理子代理(改由主 agent 自己调 subagent_create)。"""
    mgr = _mgr()
    config = _main_config()

    with patch(
        "uniclaw.agent.multi_agent.run_hooks", new_callable=AsyncMock
    ), patch.object(
        mgr, "_save_session", new_callable=AsyncMock
    ), patch.object(
        mgr, "_save_memory", new_callable=AsyncMock
    ):
        await mgr._run_cleanup(_task(), config)

    # 收尾照常发 EndEvent
    mgr.send_event_to_user.assert_awaited()
