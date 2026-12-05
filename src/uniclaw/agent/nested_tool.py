"""嵌套工具执行 —— 供 IPython 内核里的代码调用工具。

与顶层 `MultiAgent._execute_single_tool` 的区别:

| 环节 | 顶层(LLM 直接调) | 嵌套(内核代码调) |
|---|---|---|
| 权限询问 | 弹给用户确认 | **不弹**,顶层 ipython_execute 那次才是授权点 |
| UI 事件 | ToolStart/ToolStream/ToolEvent 各自建块 | **只往父块推 ToolStream**(带 ▶ 前缀),不单开块 |
| hooks | PRE/POST_TOOL_USE 全触发 | **不触发**(已在顶层那次调用里跑过) |
| 结果后处理 | 截断 / dedup / LRU touch | **相同** —— 必须复用,否则扩展工具会被 LRU 淘汰 |

不弹确认是有意的:内核里能写任意 Python,拦不住;一次代码可能调十几个工具,
逐个弹窗会把交互打爆。

UI 上不单开块也是同样的理由: 一次代码调十几个工具,若每个都建平级块,用户
分不清哪些是代码里批量调的、哪些是模型直接调的。全部流进父块(ipython_execute
那一块)与 Bash 的实时输出表现一致。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from uniclaw.tools.base import ToolRuntime
from uniclaw.utils.constants import TOOL_ERROR
from uniclaw.utils.truncation import truncate_text_by_lines

if TYPE_CHECKING:
    from uniclaw.config import AppConfig

# 嵌套调用的 tool_call_id 分隔符: 父 id + "#" + 序号
NESTED_ID_SEP = "#"

# 操作 IPython 内核自身、在嵌套调用里没有意义甚至有害的工具。
# - execute/inspect/vars/history/stop: 会与"当前正在执行的内核"争抢 exec_lock,
#   回调即永久等待(深度计数还没到上限就已卡死)。
# - start: 同 ID 报"已存在",换 ID 会真的再起一个内核(白白占资源),
#   在核心里没有合理用途。
_KERNEL_LOCKING_TOOLS = frozenset(
    {
        "ipython_execute",
        "ipython_inspect",
        "ipython_vars",
        "ipython_history",
        "ipython_stop",
        "ipython_start",
    }
)


async def execute_nested_tool(
    name: str,
    args: dict[str, Any],
    config: AppConfig,
    parent_tool_call_id: str,
    seq: int = 0,
) -> str:
    """在父进程执行一个工具,结果以文本返回给内核代码。

    Args:
        name: 工具名,如 "Bash" / "mcp_tavily_tavily_search"。
        args: 工具参数。
        config: 当前会话配置。
        parent_tool_call_id: 触发本次嵌套的 ipython_execute 的 tool_call_id。
        seq: 同一次执行内的调用序号,用于生成不重复的子 id。

    Returns:
        str: 工具返回的文本。工具报错时返回带 TOOL_ERROR 前缀的说明,
             而不是抛异常 —— 内核代码可以据此判断并换策略。
    """
    from uniclaw.tools.registry import CORE_TOOL_NAMES, ToolRegistry

    # 内核执行期间持有的锁不允许从内部再获取 —— 会永久等待。
    # 这不是"深度超限",是必然死锁,必须直接拒绝。
    if name in _KERNEL_LOCKING_TOOLS:
        return (
            f"{TOOL_ERROR}: 不能在 IPython 代码里调用 {name} —— "
            f"内核执行期间持有该内核的锁,回调它会死锁。"
            f"请直接在代码里写等价的 Python,或在下一轮对话中调用。"
        )

    # 注册表靠 _ensure_registry() 懒初始化。正常 agent 流程里早已填充,
    # 但直接调用 ipython_execute(如脚本/测试)时可能还是空的 —— 不能假设
    from uniclaw.tools import _ensure_registry

    await _ensure_registry()

    task = config.current_agent
    entries = ToolRegistry.get_instance().get_all_entries()
    entry = entries.get(name)
    if entry is None:
        return (
            f"{TOOL_ERROR}: 工具不存在: {name}(可用 tools.list() 查看全部工具名)"
        )

    # 子代理的工具边界在嵌套路径上同样生效。不做这一步的话,一个被限定为
    # 只能调 kg_* 的子代理可以借 tools.call("Bash") 绕开白名单,直接拿到
    # 任意工具(含主 agent 专属的 todolist/computer_use/restart 等)——
    # 这是真正的权限提升,不是"少弹一次确认"的设计取舍。
    # 判断函数与顶层执行共用 registry 里的公开实现(单一事实来源)。
    if config.is_sub:
        from uniclaw.tools.registry import is_parent_only_tool, whitelist_of

        if is_parent_only_tool(name):
            return (
                f"{TOOL_ERROR}: 工具 {name} 是主 agent 专属工具,子代理不可用,"
                f"请交由父 agent 处理"
            )
        whitelist = whitelist_of(task)
        if whitelist is not None and name not in whitelist:
            return (
                f"{TOOL_ERROR}: 工具 {name} 不在本子智能体声明的工具白名单内"
                f"(仅允许: {', '.join(sorted(whitelist))})"
            )

    tool = entry.tool
    child_id = f"{parent_tool_call_id}{NESTED_ID_SEP}{seq}"

    from uniclaw.agent import MultiAgent

    agent = MultiAgent.get_instance()

    # 所有输出都推到**父**工具块,而不是为每次嵌套调用单开一块。
    # 理由: 一次内核执行里可能调十几个工具,逐个建块会让界面变成一堆与
    # "ipython_execute" 平级的块,用户分不清哪些是代码里批量调的、哪些是
    # 模型直接调的。流进父块的表现与 Bash 的实时输出一致 —— 一行行往下滚,
    # 用 ▶ 前缀标明是哪个工具的哪一步。
    async def _emit(chunk: str) -> None:
        from uniclaw.agent.multi_agent import ToolStreamEvent

        await agent.send_event_to_user(
            ToolStreamEvent(
                name=f"嵌套>{name}", content=chunk, tool_call_id=parent_tool_call_id
            ),
            config,
        )

    # 起始行: 让人看到这次调用开始了、参数是什么(参数只放短预览)
    await _emit(f"\n▶ {name}({_short_args(args)})\n")

    streamed = False

    async def _stream_writer(_tool_call_id: str, content: str) -> None:
        # 工具自身的流式输出(如 Bash 的实时 stdout)原样接续在父块里
        nonlocal streamed
        if content:
            streamed = True
            await _emit(content)

    rt = ToolRuntime(config=config, tool_call_id=child_id, stream_writer=_stream_writer)

    try:
        content = await tool(**args, tool_runtime=rt)
    except Exception as e:
        # Bug 级异常(工具内的 bug 已被 Tool.__call__ 兜底,这里是更外层的问题)
        from uniclaw.console.ui import err

        await err(f"{TOOL_ERROR}: [嵌套 {name}] {e}", config, e)
        await _emit(f"  ✗ 异常: {e}\n")
        return f"{TOOL_ERROR}: {e}"

    # 扩展工具 touch:与顶层一致,否则代码里用到的工具下一轮就被 LRU 淘汰
    if name not in CORE_TOOL_NAMES:
        task.extended_mgr.touch(name)

    if isinstance(content, str):
        text = truncate_text_by_lines(content)
    else:
        from uniclaw.utils.message import extract_text

        text = extract_text(content, separator="\n")
    text = text if isinstance(text, str) else str(text)

    # 结果摘要: 单行预览,完整结果仍由父工具(ipython_execute)的最终输出承载。
    # 工具自己已经推过流(如 Bash 的实时 stdout)时跳过 —— 否则同一份内容
    # 会先滚一遍原文、再重复一行摘要。
    if not streamed:
        await _emit(f"  ⇢ {_first_line(text)}\n")
    return text


def _short_args(args: dict, limit: int = 120) -> str:
    """把工具参数渲染成单行短预览,给流式输出当标题。"""
    parts = []
    for key, value in args.items():
        shown = value if isinstance(value, str) else repr(value)
        shown = shown.replace("\n", " ")
        if len(shown) > 40:
            shown = shown[:37] + "..."
        parts.append(f"{key}={shown}")
    joined = ", ".join(parts)
    if len(joined) > limit:
        joined = joined[: limit - 3] + "..."
    return joined


def _first_line(text: str, limit: int = 200) -> str:
    """取结果的第一行,超长截断 —— 流式里只给摘要,详细看最终输出。"""
    line = text.strip().split("\n", 1)[0] if text.strip() else ""
    return line if len(line) <= limit else line[: limit - 3] + "..."
