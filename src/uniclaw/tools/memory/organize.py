"""记忆周期性整理。

每回合即将结束时按项目检查距上次整理是否超过间隔(默认 5 天,按 root_dir
各自计时)。到期则向主 agent 注入一条 [system] 提示,由主 agent 调用
subagent_create(wait=False) 启动内置的 memory-organizer 子代理在后台整理;
子代理完成后走标准的 [child_agent] 唤醒回到主 agent,由它读取结果、向用户
汇报整理结果并关闭任务(详见 tools/multi_agent/tools.py 的 subagent_create /
subagent_check_result / subagent_close)。

上次整理时间写在用户级 `~/.UniClaw/memory/organize_state.json`,key 用
规范化后的 root_dir —— 项目没有 `.UniClaw/` 也能记录,不会污染仓库,
也不会跨项目混用时间。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

from uniclaw.config import AppConfig
from uniclaw.context import Scope
from uniclaw.tools.memory.memory import Memory
from uniclaw.tools.session.session import SessionType
from uniclaw.utils.constants import SYSTEM_PREFIX

# 内置整理子代理的类型名(定义见 tools/multi_agent/sub_agent.py)
ORGANIZE_AGENT_TYPE = "memory-organizer"

# 无 root_dir 时(自由聊天等)统一记在用户级 key 下
GLOBAL_KEY = "__global__"


def state_path() -> Path:
    """状态文件路径(用户级记忆目录下)。

    与记忆文件同目录:该目录的扫描只认 `*.md`(load_all_memories 与 FTS
    索引都是 glob("*.md")),这里的 .json 不会被当成记忆解析。
    """
    return Memory.get_memory_dir(Scope.USER) / "organize_state.json"


def project_key(root_dir: Path | str | None) -> str:
    """项目在状态文件里的 key。

    统一成正斜杠小写,避免 Windows 路径大小写/分隔符差异导致同一项目
    算出两个 key,各记一份时间。str 入参一并接受(会话从磁盘恢复或
    测试环境里 root_dir 可能是字符串)。
    """
    if not root_dir:
        return GLOBAL_KEY
    return str(Path(root_dir).resolve()).replace("\\", "/").lower()


def load_state() -> dict[str, str]:
    """读取状态文件;缺失或损坏时返回空字典(不抛异常)。"""
    path = state_path()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if isinstance(v, str)}


def save_state(state: dict[str, str]) -> None:
    """原子写入状态文件(先写临时文件再替换,避免半截文件)。"""
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def is_due(
    state: dict[str, str],
    key: str,
    interval_days: int,
    now: datetime | None = None,
) -> bool:
    """该项目是否到了整理时间。

    Args:
        state: 已加载的状态字典。
        key: 项目 key(project_key 的返回值)。
        interval_days: 整理间隔(天),<=0 表示关闭。
        now: 当前时刻,测试可注入。

    Returns:
        bool: 到期返回 True;从未记录过的项目(新建文件夹等)不算到期 ——
        第一次见到时只记录计时起点,满一个间隔后才会开始提示。
    """
    if interval_days <= 0:
        return False
    raw = state.get(key)
    if not raw:
        return False
    try:
        last = datetime.fromisoformat(raw)
    except ValueError:
        return True
    return (now or datetime.now()) - last >= timedelta(days=interval_days)


def record_organized(config: AppConfig, now: datetime | None = None) -> None:
    """记录该项目的计时起点(或本次整理触发时刻)。

    调用时机有两处:
    - 注入整理提示时(而不是等子代理启动后)—— 注入即视为本周期已触发,
      避免主 agent 未响应时每回合都重复注入提示;
    - 首次见到一个新项目时 —— 写入计时起点, 让新项目满一个间隔后才开始提示。
    """
    state = load_state()
    state[project_key(config.root_dir)] = (now or datetime.now()).isoformat(
        timespec="seconds"
    )
    save_state(state)


def should_organize(config: AppConfig) -> bool:
    """判断本回合结束后是否该提示主 agent 启动记忆整理。"""
    interval = config.memory_organize_interval_days
    if not isinstance(interval, int) or interval <= 0:
        return False
    session = config.current_agent.session
    # 自由聊天(root_dir 是临时工作区,记忆无归属)与 A2A(无人值守,
    # 没有可展示整理结果的人)都不整理
    if session.session_type in (SessionType.FREE_CHAT, SessionType.A2A):
        return False
    if not config.model_name and not config.mini_model_name:
        return False
    return is_due(load_state(), project_key(config.root_dir), interval)


def organize_prompt(config: AppConfig) -> str | None:
    """到期则返回要注入主 agent 的 [system] 提示,否则返回 None。"""
    if not should_organize(config):
        return None
    interval = config.memory_organize_interval_days
    return (
        f"{SYSTEM_PREFIX}(memory-organize) 当前项目距上次记忆整理已超过 "
        f"{interval} 天。\n"
        "请在后台启动记忆整理子代理(不阻塞当前对话):\n"
        f'调用 subagent_create(prompt="整理当前项目的记忆系统(任务: all)", '
        f'subagent_type="{ORGANIZE_AGENT_TYPE}", name="记忆整理", wait=False)\n'
        "整理完成后该子代理会以 [child_agent] 消息唤醒你:请用 subagent_check_result "
        "读取结果,用一两句话向用户汇报整理结果(合并几组、删除几条、新增几条),"
        "然后用 subagent_close 关闭该任务。"
    )


def claim_organize_prompt(config: AppConfig) -> str | None:
    """到期则返回提示并记录本次触发时刻,否则返回 None。

    首次见到该项目(状态文件里没有它的记录, 如刚建的文件夹)时,
    只记录计时起点并返回 None —— 新项目不该一上来就被提示"超过 5 天没整理"。
    供主循环一次调用同时完成"是否到期 + 记录时间":记录放在注入同一处,
    避免调用方漏掉 record_organized 导致每回合重复注入。
    """
    state = load_state()
    key = project_key(config.root_dir)
    if key not in state:
        record_organized(config)
        return None
    prompt = organize_prompt(config)
    if prompt is None:
        return None
    record_organized(config)
    return prompt