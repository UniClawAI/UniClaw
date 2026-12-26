"""子代理不建自动检查点。

检查点会对整个仓库 git stash,子代理(尤其后台/并行)不该碰用户未提交的改动。
覆盖 _run 的 checkpoint 分支:主 agent 建,子代理一律跳过,且不发送
CheckpointStartEvent/CheckpointEndEvent(否则前端 spinner 会残留)。
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from uniclaw.agent import AgentStatus, MultiAgent


def _mgr():
    mgr = MultiAgent.__new__(MultiAgent)
    mgr.send_event_to_user = AsyncMock()
    return mgr


def _config(is_sub: bool):
    config = MagicMock()
    config.is_sub = is_sub
    config.depth = 1 if is_sub else 0
    config.root_dir = "/tmp/proj"
    config.explain_mode = False
    config.skip_checkpoint = False  # 字段已删除;故意保留以证明逻辑不依赖它
    task = MagicMock()
    task.status = AgentStatus.RUNNING
    task.cancel_event = asyncio.Event()
    task.session.root_dir = "/tmp/proj"
    config.current_agent = task
    return config


async def _run_until_llm(mgr, config):
    """执行 _run,在第一次 LLM 调用处停下(只关心 checkpoint 阶段)。"""
    with patch(
        "uniclaw.agent.multi_agent.create_checkpoint", new_callable=AsyncMock
    ) as create_cp, patch.object(
        mgr, "_run_init", new_callable=AsyncMock, return_value=123
    ), patch(
        "uniclaw.agent.multi_agent.build_system_prompt",
        new_callable=AsyncMock,
        return_value="sys",
    ), patch(
        "uniclaw.agent.multi_agent.get_core_tools",
        new_callable=AsyncMock,
        return_value=[],
    ), patch(
        "uniclaw.agent.multi_agent.get_tools",
        new_callable=AsyncMock,
        return_value=[],
    ):
        # 让主循环立刻结束:LLM 连续返回 None 时 _run 会把控制权交回调用方,
        # 这里只验证 checkpoint 是否被调用,不关心后续
        with patch.object(
            mgr, "_stream_response", new_callable=AsyncMock, return_value=None
        ):
            try:
                await mgr._run("hi", None, config)
            except Exception:
                pass  # 后续流程与检查点无关
    return create_cp


@pytest.mark.asyncio
async def test_main_agent_creates_checkpoint():
    """主 agent 仍按原逻辑建检查点。"""
    create_cp = await _run_until_llm(_mgr(), _config(is_sub=False))
    create_cp.assert_awaited_once()
    assert create_cp.await_args.args[0] == "/tmp/proj"


@pytest.mark.asyncio
async def test_sub_agent_skips_checkpoint():
    """子代理不建检查点(不论 skip_checkpoint 字段为何值)。"""
    create_cp = await _run_until_llm(_mgr(), _config(is_sub=True))
    create_cp.assert_not_called()


@pytest.mark.asyncio
async def test_sub_agent_sends_no_checkpoint_events():
    """子代理连 CheckpointStart/EndEvent 都不该发,否则前端 spinner 残留。"""
    from uniclaw.agent import CheckpointEndEvent, CheckpointStartEvent

    mgr = _mgr()
    await _run_until_llm(mgr, _config(is_sub=True))

    sent = [c.args[0] for c in mgr.send_event_to_user.await_args_list]
    assert not any(
        isinstance(e, (CheckpointStartEvent, CheckpointEndEvent)) for e in sent
    ), f"子代理发出了检查点事件: {sent}"
