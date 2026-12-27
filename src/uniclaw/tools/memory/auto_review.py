from __future__ import annotations

from typing import TYPE_CHECKING

from uniclaw.tools.memory.consolidate import consolidate_session
from uniclaw.tools.memory.memory import Memory
from uniclaw.utils.constants import SYSTEM_PREFIX

if TYPE_CHECKING:
    from uniclaw.config import AppConfig

REVIEW_INTERVAL_USER_MESSAGES = 10


def _is_system_injection(msg) -> bool:
    """判断是否为系统注入的 [system] 消息(时间感知/压缩预警/续工提示等)。"""
    text = msg.to_content() if hasattr(msg, "to_content") else ""
    return text.strip().startswith(SYSTEM_PREFIX)


def _user_message_indices(session) -> list[int]:
    """返回会话中所有真实用户发言的消息下标(排除 [system] 注入消息)。"""
    return [
        i
        for i, msg in enumerate(session)
        if getattr(msg, "role", None) == "user" and not _is_system_injection(msg)
    ]


async def review_and_save_if_due(config: AppConfig) -> list[Memory]:
    """每 10 条用户消息自动回顾一次会话,提取值得长期保存的记忆。

    计数口径是**真实用户发言数**(排除 [system] 注入消息),不是会话的全部
    消息数 —— assistant/tool 消息和系统提示每轮都会成倍增加,按全部消息计数
    会让回顾频率变成设计的 3~5 倍。

    Args:
        config: 应用配置,传递给 consolidate_session

    Returns:
        本次回顾保存的记忆列表,未达到间隔时返回空列表
    """
    task = config.current_agent
    indices = _user_message_indices(task.session)
    current_count = len(indices)
    last_reviewed = int(getattr(task, "memory_review_user_count", 0) or 0)

    if current_count - last_reviewed < REVIEW_INTERVAL_USER_MESSAGES:
        return []

    # 从上一次回顾前半个间隔处的用户消息开始切片(带少量上下文)
    start_user_idx = max(last_reviewed - REVIEW_INTERVAL_USER_MESSAGES // 2, 0)
    start_msg_idx = indices[start_user_idx] if start_user_idx < len(indices) else 0
    memories = await consolidate_session(task.session[start_msg_idx:], config)
    setattr(task, "memory_review_user_count", current_count)
    return memories
