"""
会话管理工具

提供 AI 可直接调用的会话管理功能,包括查看会话列表、查看会话详情、删除会话等。
"""

from __future__ import annotations

from datetime import datetime

from uniclaw.tools.base import tool, ToolRuntime
from uniclaw.utils.constants import TOOL_ERROR
from uniclaw.tools.session.session_manager import SessionManager
from uniclaw.console.ui import ok, err, warn


def _fmt_time(value: str) -> str:
    """统一时间显示为 `YYYY-MM-DD HH:MM:SS`。

    入参可能是 ISO 带微秒/时区(start_time)或 `YYYY-MM-DD HH:MM:SS`
    (end_time),格式不一致会让"开始/结束"看起来像两种时钟;解析失败
    原样返回,不吞掉陌生格式。

    Args:
        value: 原始时间字符串。

    Returns:
        str: 统一格式的时间;空值/无法解析时原样返回。
    """
    v = (value or "").strip()
    if not v:
        return ""
    try:
        return datetime.fromisoformat(v).strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return v


@tool
def session_list(
    limit: int = 20,
) -> str:
    """
    列出保存的会话历史,显示会话ID、标题、时间和消息数量等信息。

    Args:
        task_id: 可选,按任务ID筛选会话
        limit: 返回的最大会话数量,默认20

    Returns:
        str: 格式化的会话列表信息

    Examples:
        # 列出最近20个会话
        session_list()

        # 列出最近50个会话
        session_list(limit=50)
    """
    # limit<=0 必须校验 —— 否则会被当成"不限量",一次返回全部会话(实测 52 个)
    if limit <= 0:
        return (
            f"{TOOL_ERROR}: limit 必须是正整数,收到: {limit!r}"
            f"(默认 20;不要用 0 表示不限量)"
        )

    # 默认不含已归档会话 —— 归档是"移出视野"的动作,不应出现在常规工具列表
    sessions = SessionManager.list_sessions(limit=limit, archived=False)

    if not sessions:
        return "没有找到任何会话历史"

    lines = []
    lines.append(f"📋 会话列表(共 {len(sessions)} 个):")
    lines.append("=" * 60)

    for idx, s in enumerate(sessions, 1):
        session_id = s.get("session_id", "unknown")
        title = s.get("title", "无标题")
        message_count = s.get("message_count", 0)
        start_time = s.get("start_time", "")
        end_time = s.get("end_time", "")

        lines.append(f"\n[{idx}] {title}")
        lines.append(f"    会话ID: {session_id}")
        lines.append(f"    消息数: {message_count}")
        if start_time:
            lines.append(f"    开始时间: {_fmt_time(start_time)}")
        if end_time:
            lines.append(f"    结束时间: {_fmt_time(end_time)}")

    lines.append("\n" + "=" * 60)
    lines.append("💡 使用 session_detail 查看详情,使用 session_delete 删除会话")

    return "\n".join(lines)


@tool
def session_detail(
    session_id: str,
) -> str:
    """
    查看指定会话的详细信息,包括完整的会话历史。

    Args:
        session_id: 会话ID(从 session_list 获取)

    Returns:
        str: 会话的详细信息

    Examples:
        # 查看指定会话详情
        session_detail(session_id="20260520_105455_a3f2b8c1-4d5e-6f7a-8b9c-0d1e2f3a4b5c")
    """

    session = SessionManager.load_session(session_id)

    if not session:
        return f"{TOOL_ERROR}: 未找到会话ID为 '{session_id}' 的会话"

    messages = session.to_openai_messages()

    lines = []
    lines.append(f"📝 会话详情:{session.title or '无标题'}")
    lines.append("=" * 60)

    # 基本信息
    lines.append(f"会话ID: {session_id}")
    lines.append(f"消息数量: {len(messages)}")
    if session.start_time:
        lines.append(f"开始时间: {_fmt_time(str(session.start_time))}")

    # Token统计
    tokens = session.estimate_tokens()
    lines.append(f"\nToken统计:")
    lines.append(f"  估算Token: {tokens}")

    # 会话历史
    if messages:
        lines.append("\n" + "=" * 60)
        lines.append("会话历史:")
        lines.append("=" * 60)
        lines.append(session.to_str())

    return "\n".join(lines)


@tool
async def session_delete(
    session_id: str,
    tool_runtime: ToolRuntime = None,
) -> str:
    """
    删除指定的会话历史。

    ⚠️ 警告:此操作不可恢复,请谨慎使用。

    Args:
        session_id: 要删除的会话ID(从 session_list 获取)

    Returns:
        str: 删除操作结果

    Examples:
        # 删除指定会话
        session_delete(session_id="20260520_105455_a3f2b8c1-4d5e-6f7a-8b9c-0d1e2f3a4b5c")
    """

    # 先确认会话存在
    session = SessionManager.load_session(session_id)
    if not session:
        return f"{TOOL_ERROR}: 未找到会话ID为 '{session_id}' 的会话"

    title = session.title or "无标题"

    config = tool_runtime.config

    # 执行删除
    success = await SessionManager.delete_session(session_id, config=config)

    if success:
        await ok(f"✓ 已删除会话: {title}", config)
        # WebUI 模式:通知前端会话已删除
        if config and config.is_webui:
            try:
                from uniclaw.webui.ws import notify_session_deleted

                await notify_session_deleted(session_id, config.root_dir)
            except (OSError, RuntimeError) as e:
                await warn(
                    f"通知前端会话删除失败(会话ID: {session_id}): {type(e).__name__}: {e}",
                    config,
                )
        return f"✅ 成功删除会话 '{title}'\n会话ID: {session_id}"
    else:
        await err(f"✗ 删除会话失败: {title}", config)
        return f"{TOOL_ERROR}: 删除会话失败: {title}\n会话ID: {session_id}"


@tool
async def session_update_title(
    session_id: str,
    title: str,
    tool_runtime: ToolRuntime = None,
) -> str:
    """
    更新指定会话的标题。

    Args:
        session_id: 会话ID(从 session_list 获取)
        title: 新的标题

    Returns:
        str: 更新操作结果

    Examples:
        # 更新会话标题
        session_update_title(
            session_id="20260520_105455_a3f2b8c1-4d5e-6f7a-8b9c-0d1e2f3a4b5c",
            title="新的会话标题"
        )
    """

    # 先确认会话存在
    session = SessionManager.load_session(session_id)
    if not session:
        return f"{TOOL_ERROR}: 未找到会话ID为 '{session_id}' 的会话"

    old_title = session.title or "无标题"

    config = tool_runtime.config

    # 执行更新(write_text / _save_metadata 在 SessionManager 内部 try 之外,OSError 会上抛)
    try:
        success = SessionManager.update_title(session_id, title)
    except OSError as e:
        await err(f"✗ 更新会话标题失败: {session_id}", config)
        return (
            f"{TOOL_ERROR}: 更新会话标题时写入文件失败"
            f"(会话ID: {session_id}, 新标题: {title}): {type(e).__name__}: {e}"
        )

    if success:
        await ok(f"✓ 已更新会话标题: {old_title} -> {title}", config)
        return f"✅ 成功更新会话标题\n旧标题: {old_title}\n新标题: {title}\n会话ID: {session_id}"
    else:
        await err(f"✗ 更新会话标题失败: {session_id}", config)
        return f"{TOOL_ERROR}: 更新会话标题失败\n会话ID: {session_id}"


def get_tools() -> list:
    """获取会话管理工具列表"""
    return [
        session_list,
        session_detail,
        session_delete,
        session_update_title,
    ]


def get_all_tools() -> list:
    """获取所有会话管理工具(与 get_tools 相同)"""
    return get_tools()
