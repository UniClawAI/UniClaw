import math
import sqlite3
import time
from pathlib import Path

from uniclaw.tools.base import tool, ToolRuntime
from uniclaw.console.ui import warn
from uniclaw.tools.memory.context import ai_select_memories, memory_freshness_text
from uniclaw.utils.constants import TOOL_ERROR
from .memory import Memory, MemorySource, MemoryType, Scope

# RRF(Reciprocal Rank Fusion)常数: 分数 = sum(1 / (RRF_K + rank))
RRF_K = 60


def _recency(mtime_s: float, now: float) -> float:
    """按文件修改时间衰减的近期性因子(半衰期 ≈ 21 天)。"""
    age_days = max(0, (now - mtime_s) / 86400)
    return math.exp(-age_days / 30)


@tool
def memory_save(
    name: str,
    description: str,
    content: str,
    scope: Scope,
    type: MemoryType = MemoryType.user,
    source: MemorySource = MemorySource.user,
    confidence: float = 1,
    force: bool = False,
    tool_runtime: ToolRuntime = None,
) -> str:
    """
    保存一条持久化记忆,可记录用户偏好、项目信息、反馈等。

    同名记忆已存在且内容不同时默认不覆盖,而是返回新旧内容对比由调用方决定:
    用 force=True 替换,或换个 name 另存。

    Args:
        name: 记忆名称,唯一标识。"分类-子分类-具体描述",尽量详细避免重名。
        description: 一句话说明这条记忆的用途。
        content: 要保存的正文内容。
        scope: 作用域。user=对所有项目可见,project=仅当前项目可见。
        type: 记忆类型,默认 user。
        source: 记忆来源,默认 user。
        confidence: 置信度 0~1,默认 1。
        force: 同名且内容不同时是否用新记忆覆盖旧记忆,默认 False。

    Returns:
        str: 保存结果;同名冲突时返回新旧记忆对比与处理建议。
    """
    config = tool_runtime.config
    # user scope 不需要 root_dir；project scope 需要 root_dir(无 root_dir 时 fallback 到用户级)
    if not name.strip():
        return f"{TOOL_ERROR}: 记忆名称 name 不能为空"
    if not content.strip():
        return f"{TOOL_ERROR}: 记忆内容 content 不能为空"
    if not (0 <= confidence <= 1):
        return f"{TOOL_ERROR}: confidence 必须在 0~1 之间,收到: {confidence}"

    memory_scope: Scope | Path = (
        config.root_dir if scope == Scope.PROJECT and config.root_dir else Scope.USER
    )
    memory = Memory(
        name=name,
        description=description,
        content=content,
        type=type,
        source=source,
        scope=memory_scope,
        confidence=confidence,
    )

    try:
        result = memory.save_memory(force=force)
    except OSError as e:
        return (
            f"{TOOL_ERROR}: 保存记忆 '{name}' (作用域: {scope}) 失败"
            f"(路径: {memory.filename}): {type(e).__name__}: {e}"
        )

    if result["status"] == "identical":
        return result["message"]

    if result["status"] == "replaced":
        old = result["existing"]
        return (
            f"记忆 '{name}' 已强制替换。\n\n"
            f"旧记忆:\n"
            f"  描述:{old['description']}\n"
            f"  内容:{old['content']}\n"
            f"  类型:{old['type']}  作用域:{old['scope']}  "
            f"来源:{old['source']}  置信度:{old['confidence']}\n\n"
            f"新记忆:\n"
            f"  描述:{description}\n"
            f"  内容:{content}\n"
            f"  类型:{type}  作用域:{scope}  来源:{source}  置信度:{confidence}"
        )

    if result["status"] == "conflict":
        old = result["existing"]
        return (
            f"冲突:记忆 '{name}' 已存在且内容不同,请决定如何处理。\n\n"
            f"已有记忆:\n"
            f"  描述:{old['description']}\n"
            f"  内容:{old['content']}\n"
            f"  类型:{old['type']}  置信度:{old['confidence']}\n\n"
            f"新记忆:\n"
            f"  描述:{description}\n"
            f"  内容:{content}\n"
            f"  类型:{type}  置信度:{confidence}\n\n"
            f"处理方式:\n"
            f"1. 合并/覆盖:使用 force=True 调用 {memory_save.name},直接用新记忆替换旧记忆\n"
            f"2. 改名保存:直接用不同名称调用 {memory_save.name}(保留旧记忆)"
        )

    return result["message"]


@tool
async def memory_delete(name: str, scope: Scope, tool_runtime: ToolRuntime = None) -> str:
    """
    按名称删除一条持久化记忆。永久删除,不可恢复。

    Args:
        name: 要删除的记忆名称。
        scope: 在哪个作用域查找:user=用户级,project=项目级。

    Returns:
        str: 删除结果消息。
    """
    config = tool_runtime.config
    # user scope 不需要 root_dir；project scope 需要从 config 获取 root_dir(无 root_dir 时 fallback 到用户级)
    memory_scope: Scope | Path = (
        config.root_dir if scope == Scope.PROJECT and config.root_dir else Scope.USER
    )
    # 获取记忆文件路径并删除对应的记忆文件
    memory_path = Memory.get_memory_path(memory_scope, name)
    if not memory_path.exists():
        return f"{TOOL_ERROR}: 记忆 '{name}' 不存在(作用域: {scope})"
    try:
        memory_path.unlink()
    except OSError as e:
        return (
            f"{TOOL_ERROR}: 删除记忆 '{name}' (作用域: {scope}) 的文件失败"
            f"(路径: {memory_path}): {type(e).__name__}: {e}"
        )

    # 重建索引以保持数据一致性
    try:
        Memory.rebuild_index(memory_scope)
    except OSError as e:
        return (
            f"{TOOL_ERROR}: 记忆 '{name}' (作用域: {scope}) 的文件已删除,但重建索引失败"
            f"(目录: {memory_path.parent}): {type(e).__name__}: {e}"
        )

    # 同步 FTS5 索引
    try:
        from .fts import remove_memory

        remove_memory(memory_path)
    except (sqlite3.Error, OSError, RuntimeError) as e:
        await warn(
            f"FTS 索引删除失败(记忆: {name}, 作用域: {scope}): {type(e).__name__}: {e}",
            config,
        )

    return f"记忆已删除: '{name}' (作用域: {scope})"


@tool
def memory_list(scope: Scope, tool_runtime: ToolRuntime = None):
    """
    列出记忆条目(类型、作用域、名称、置信度、来源及描述)。

    Args:
        scope: 筛选范围:user=仅用户级,project=仅项目级,all=两者都列出。

    Returns:
        str: 格式化的记忆列表;无记忆时返回提示。
    """
    config = tool_runtime.config
    # 根据scope参数确定要查询的作用域范围
    root_dir = config.root_dir
    if scope == Scope.PROJECT:
        memories = (
            Memory.load_all_memories(scope=root_dir)
            if root_dir
            else Memory.load_all_memories(scope=Scope.USER)
        )
    elif scope == Scope.ALL:
        memories = (
            Memory.load_all_memories(scope=root_dir)
            + Memory.load_all_memories(scope=Scope.USER)
            if root_dir
            else Memory.load_all_memories(scope=Scope.USER)
        )
    else:
        memories = Memory.load_all_memories(scope=Scope.USER)
    # 处理无记忆的情况,返回友好的提示信息
    if not memories:
        return "未存储任何记忆。" if scope == Scope.ALL else f"未存储{scope}记忆。"

    # 构建记忆列表的格式化输出
    lines = [f"共 {len(memories)} 条记忆:"]
    for memory in memories:
        # 构建置信度和来源的元数据标签
        conf_tag = f" conf:{memory.confidence:.0%}" if memory.confidence < 1.0 else ""
        src_tag = (
            f" src:{memory.source}" if memory.source and memory.source != "user" else ""
        )
        meta = f"{conf_tag}{src_tag}".strip()
        tag = f"[{memory.type:9s}|{memory.scope_name:7s}]"
        lines.append(f"  {tag} {memory.name}{(' — ' + meta) if meta else ''}")

        # 如果记忆有描述信息,则追加显示
        if memory.description:
            lines.append(f"    {memory.description}")
    return "\n".join(lines)


@tool
async def memory_search(
    query: str, max_results: int = 5, tool_runtime: ToolRuntime = None
) -> str:
    """
    搜索记忆条目(FTS5 全文检索 + AI 语义补充,按相关性与置信度综合排序)。

    Args:
        query: 搜索关键词,在记忆的名称、描述、内容中匹配。
        max_results: 最多返回的条数,默认 5。

    Returns:
        str: 格式化的搜索结果;无匹配时返回提示。
    """
    config = tool_runtime.config
    if not query or not query.strip():
        return f"{TOOL_ERROR}: query 不能为空(收到: {query!r});请提供要搜索的关键词"
    root_dir = config.root_dir

    # 收集所有记忆目录(传给 fts_search 定位数据库文件)
    user_memory_dir = Memory.get_memory_dir(Scope.USER)
    memory_dirs = [user_memory_dir]
    if root_dir:
        project_memory_dir = Memory.get_memory_dir(root_dir)
        memory_dirs.append(project_memory_dir)
    memory_dirs = [d for d in memory_dirs if d.exists()]

    # 加载所有记忆(用于 AI fallback 和综合排序)
    memories = Memory.load_all_memories(scope=Scope.USER)
    if root_dir:
        memories += Memory.load_all_memories(scope=root_dir)
    if not memories:
        return "未找到匹配的记忆。"

    # Phase 1: FTS5 BM25 搜索
    from .fts import fts_search

    try:
        fts_hits = fts_search(query, memory_dirs, max_results=max_results)
    except sqlite3.Error as e:
        await warn(
            f"FTS 记忆搜索失败,回退 AI 检索(查询: {query}): {type(e).__name__}: {e}",
            config,
        )
        fts_hits = []

    # 将 FTS 结果映射回 Memory 对象
    path_to_memory = {str(m.filename.resolve()): m for m in memories}
    keyword_results = []
    if fts_hits:
        for hit in fts_hits:
            memory = path_to_memory.get(hit["path"])
            if not memory:
                continue
            try:
                mtime_s = Path(memory.filename).stat().st_mtime
            except OSError:
                # 并发删除: 记忆文件已消失,跳过此条
                continue
            keyword_results.append(
                {
                    "name": memory.name,
                    "description": memory.description,
                    "type": memory.type,
                    "scope": memory.scope_name,
                    "content": memory.content,
                    "filename": memory.filename,
                    "mtime_s": mtime_s,
                    "freshness_text": memory_freshness_text(mtime_s),
                    "confidence": memory.confidence,
                    "source": memory.source,
                    "memory": memory,
                    "snippet": hit.get("snippet", ""),
                }
            )

    # Phase 2: AI 语义搜索(FTS5 结果不足时补充)
    ai_results = []
    if len(keyword_results) < max_results:
        try:
            ai_results = await ai_select_memories(
                query, memories, max_results, config=config
            )
        except (RuntimeError, OSError) as e:
            await warn(
                f"AI 记忆语义检索失败,仅返回关键词结果(查询: {query}): "
                f"{type(e).__name__}: {e}",
                config,
            )
            ai_results = []

    if not keyword_results and not ai_results:
        return "未找到匹配的记忆。"

    # 两路检索的分数不可比: FTS 的归一化 BM25 在 [0,1], AI 命中没有 bm25_score
    # (恒为 0)。直接加权相加会让关键词命中天然压过语义命中, max_results 小时
    # AI 结果可能全被挤掉。改用 RRF(按各路排名融合)消除量纲差异: 两路都命中的
    # 条目分最高, 其次是在任一路排名靠前的; 再与置信度 × 近期性各占一半排序。
    now = time.time()
    fused: dict[Path, dict] = {}
    for channel in (keyword_results, ai_results):
        for rank, r in enumerate(channel):
            entry = fused.setdefault(r["filename"], {**r, "_rrf": 0.0})
            entry["_rrf"] += 1.0 / (RRF_K + rank)
    max_rrf = max((r["_rrf"] for r in fused.values()), default=0.0)
    for r in fused.values():
        rrf_part = r["_rrf"] / max_rrf if max_rrf > 0 else 0.0
        cr_part = r.get("confidence", 1.0) * _recency(r["mtime_s"], now)
        r["_rank"] = rrf_part * 0.5 + cr_part * 0.5
    results = sorted(fused.values(), key=lambda r: r["_rank"], reverse=True)[
        :max_results
    ]

    # 为返回的记忆条目更新 last_used_at
    for r in results:
        if r.get("filename"):
            try:
                r["memory"].touch_last_used()
            except OSError as e:
                await warn(
                    f"更新记忆使用时间失败(记忆: {r['name']}, 路径: {r['filename']}): "
                    f"{type(e).__name__}: {e}",
                    config,
                )

    # 格式化输出结果
    lines = [f"Found {len(results)} relevant memory/memories for '{query}':", ""]
    for r in results:
        freshness = f"  ⚠ {r['freshness_text']}" if r["freshness_text"] else ""
        conf = r.get("confidence", 1.0)
        src = r.get("source", "user")
        meta_tag = ""
        if conf < 1.0 or src != "user":
            meta_tag = f"  [conf:{conf:.0%} src:{src}]"
        snippet_text = ""
        if r.get("snippet"):
            snippet_text = f"\n  匹配: {r['snippet']}"
        lines.append(
            f"[{r['type']}/{r['scope']}] {r['name']}{meta_tag}\n"
            f"  {r['description']}\n"
            f"  {r['content'][:200]}{'...' if len(r['content']) > 200 else ''}"
            f"{snippet_text}{freshness}"
        )
    return "\n\n".join(lines)


def get_tools() -> list:
    """获取记忆工具列表"""
    return [memory_save, memory_delete, memory_list, memory_search]


def get_all_tools() -> list:
    """获取所有记忆工具(无条件返回)"""
    return get_tools()
