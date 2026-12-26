"""子代理通用启动层。

`subagent_create`(LLM 工具)的统一入口。子代理的配置全部继承父级
(权限模式、run_mode、spinner、output_callback),wait=True/False 决定
同步还是异步:同步共享父事件队列,异步完成后以 [child_agent] 唤醒父代理。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from uniclaw.config import AppConfig

if TYPE_CHECKING:
    from uniclaw.agent import AgentTask
    from uniclaw.tools.multi_agent.sub_agent import AgentDefinition


async def _ensure_tool_registry() -> None:
    """预热工具注册表。

    `start_sub_agent` 里 `agent_def.tools` 经 `ToolRegistry.resolve_tools()`
    解析,注册表为空时返回空列表;而 `_run` 把空列表解释为"不限制工具" ——
    白名单静默失效,子代理反而拿到全部工具。每次 spawn 前确保已初始化
    (幂等,首次调用后才真正构建)。
    """
    from uniclaw.tools import get_core_tools

    await get_core_tools()


async def spawn_sub_agent(
    *,
    parent_config: AppConfig,
    prompt: str,
    name: str,
    agent_def: AgentDefinition | None = None,
    tool_call_id: str = "",
    wait: bool = True,
    isolation: bool = False,
) -> AgentTask:
    """创建并启动子代理(通用入口)。

    Args:
        parent_config: 父配置。子代理的 config 由
            `create_sub_config()` 派生(同 root_dir、depth+1)。
        prompt: 子代理的任务提示。
        name: 子代理名称。
        agent_def: 专用代理定义(模型覆盖 / 系统提示 / 工具白名单)。
        tool_call_id: 创建该子代理的工具调用 ID,前端据此把子代理事件
            关联回对应的工具块。
        wait: True 同步(阻塞等结果),False 异步(立即返回)。
        isolation: 新建 git worktree 隔离工作区。

    Returns:
        AgentTask: 已启动(或启动失败)的子代理任务。
    """
    from uniclaw.agent import MultiAgent

    await _ensure_tool_registry()

    # 普通子代理:权限模式、run_mode、spinner、output_callback 一律继承父级
    sub_config = parent_config.create_sub_config(
        name=name,
        prompt=prompt,
        tool_call_id=tool_call_id,
    )
    mgr = MultiAgent.get_instance()
    return await mgr.start_sub_agent(
        user_message=prompt,
        config=sub_config,
        system_prompt=None,
        agent_def=agent_def,
        isolation=isolation,
        inherit_events=wait,
        notify_parent=not wait,
        keep_alive=not wait,
    )
