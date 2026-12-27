"""记忆整理子代理的端到端流程(LLM 用 stub 替身)。

验证新方案下的完整链路:
- 到期 → organize_prompt 生成 [system] 提示
- 主 agent 经 subagent_create 启动内置 memory-organizer 子代理
- 子代理真实跑完并产出整理报告
- 注入提示时记录触发时刻,下次需等满间隔
"""

import asyncio
from datetime import datetime, timedelta

import pytest

from uniclaw.config import AppConfig, Permissions, RunMode
from uniclaw.tools.memory import organize as org
from uniclaw.tools.session.session import StreamChunk

_llm_calls: list[int] = []


async def _fake_astream(system_prompt, session, **kwargs):
    """每轮返回一个不调工具的普通回复;整理子代理因此一轮结束。"""
    _llm_calls.append(1)
    yield StreamChunk(content="合并 2 组,删除 1 条,新增 3 条记忆。")


@pytest.fixture
def state_dir(tmp_path, monkeypatch):
    path = tmp_path / "memory" / "organize_state.json"
    monkeypatch.setattr(org, "state_path", lambda: path)
    return path


def _main_config(tmp_path, monkeypatch):
    """构造主会话配置(深度 0,有事件队列与消费者)。"""
    from uniclaw.agent import AgentTask
    from uniclaw.spinner import NoopSpinner
    from uniclaw.tools.session.session import Session, SessionType

    monkeypatch.setattr(
        "uniclaw.provider.astream", _fake_astream, raising=False
    )
    monkeypatch.setattr(
        "uniclaw.agent.multi_agent.astream", _fake_astream, raising=False
    )

    session = Session(root_dir=tmp_path, session_type=SessionType.CONSOLE)
    task = AgentTask(name="root", prompt="", session=session)
    task.event_queue = asyncio.Queue()

    return AppConfig(
        current_agent=task,
        model_name=["stub-model"],
        mini_model_name=["stub-model"],
        permission_mode=Permissions.ACCEPT_ALL,
        run_mode=RunMode.CONSOLE,
        spinner=NoopSpinner(),
    )


@pytest.fixture(autouse=True)
def reset_counter():
    _llm_calls.clear()
    yield


@pytest.mark.asyncio
async def test_organize_subagent_runs_end_to_end(state_dir, tmp_path, monkeypatch):
    config = _main_config(tmp_path, monkeypatch)
    key = org.project_key(tmp_path)

    # 0) 新项目第一次见到只写计时起点,不提示;模拟满 5 天后才到期
    assert org.claim_organize_prompt(config) is None
    state = org.load_state()
    assert key in state
    state[key] = (datetime.now() - timedelta(days=6)).isoformat(timespec="seconds")
    org.save_state(state)

    # 1) 到期 → organize_prompt 生成 [system] 提示(含启动方式)
    prompt = org.organize_prompt(config)
    assert prompt is not None
    assert "memory-organizer" in prompt

    # 2) 主 agent 按提示调用 subagent_create:
    #    走标准 spawn 路径启动内置 memory-organizer 子代理
    from uniclaw.tools.base import ToolRuntime
    from uniclaw.tools.multi_agent.tools import subagent_create

    rt = ToolRuntime(config=config)
    text = await subagent_create(
        prompt="整理当前项目的记忆系统(任务: all)",
        subagent_type=org.ORGANIZE_AGENT_TYPE,
        name="记忆整理",
        wait=True,
        tool_runtime=rt,
    )
    assert "智能体:记忆整理" in text
    assert _llm_calls, "整理子代理没有真正调用 LLM"
    assert "合并 2 组" in text

    # 3) claim_organize_prompt 注入提示并记录触发时刻(主循环同款入口),
    #    记录后立刻再判到期应为 False
    org.claim_organize_prompt(config)
    state = org.load_state()
    assert key in state, f"整理未落盘触发时刻: {state}"
    last = datetime.fromisoformat(state[key])
    assert abs((datetime.now() - last).total_seconds()) < 120
    assert org.is_due(state, key, 7) is False

    # 子代理跑完后已从父 sub_configs 摘除(同步子代理自动回收)
    assert all(
        not (sub.current_agent.name == "记忆整理") for sub in config.sub_configs
    )
