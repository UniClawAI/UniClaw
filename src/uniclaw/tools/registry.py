"""工具注册表 — 管理核心工具和扩展工具的发现与加载。

对齐 Anthropic 的 defer_loading 模式:
- 核心工具(defer_loading: false):始终加载完整 schema
- 扩展工具(defer_loading: true):初始不加载,通过 search_tools 按需发现
"""

from __future__ import annotations

import re
from collections import deque
from dataclasses import dataclass
from typing import Optional

from rank_bm25 import BM25Okapi
from uniclaw.utils.tokenize import tokenize as _tokenize

from .base import Tool, tool, ToolRuntime

# ── 工具分类定义 ──────────────────────────────────────────────

# 插件工具分类(与 tools/plugins 保持一致的常量,避免魔法字符串)
PLUGIN_CATEGORY = "插件"


def _build_core_tools() -> list:
    """从核心工具对象动态构建核心工具列表(避免硬编码字符串)。"""
    from .fs import Read, Write, Edit, Glob
    from .apply_patch import apply_patch
    from .shell import Bash, Grep
    from .web import webFetch
    from .search import webSearch
    from .memory.tools import memory_save, memory_delete, memory_list, memory_search
    from .plan import enter_plan_mode, exit_plan_mode
    from .skill.tools import skill_suggest, skill_read
    from .ipython.tools import ipython_execute

    return [
        Read,
        Write,
        Edit,
        Glob,
        apply_patch,
        Bash,
        Grep,
        webFetch,
        webSearch,
        memory_save,
        memory_delete,
        memory_list,
        memory_search,
        enter_plan_mode,
        exit_plan_mode,
        skill_suggest,
        skill_read,
        # 只提升 ipython_execute: 它的 tools.call 是"连续调用工具、中间结果
        # 不进上下文"的唯一入口,藏在扩展池里模型根本不会想到。其余 ipython_*
        # 仍是扩展工具,按需搜索加载。
        ipython_execute,
    ]


CORE_TOOLS = _build_core_tools()


def _tool_name(t) -> str:
    """取工具规范名;对未用 @tool 装饰的裸函数给出点名报错。

    装饰器丢失时这里以前是 AttributeError "'function' object has no
    attribute 'name'",定位不到是谁 —— 明确点名可直接修。
    """
    name = getattr(t, "name", None)
    if not name:
        raise TypeError(
            f"工具 {getattr(t, '__name__', t)!r} 未用 @tool 装饰"
            f"(收到 {type(t).__module__}.{type(t).__name__}),"
            f"请检查其定义处的装饰器"
        )
    return name


CORE_TOOL_NAMES = {_tool_name(t) for t in CORE_TOOLS}

# cu_* 家族共享检索词。查询 "computer_use" 分词为 computer/use,而工具名是
# cu_* 前缀、类别是中文"计算机操作",与查询无共同词元会导致 BM25 全 0,
# 搜 "computer_use" 反而命中一堆带 "use"/"computer" 的无关工具。
_CU_FAMILY_KEYWORDS = [
    "computer_use",
    "computer use",
    "computer-use",
    "desktop automation",
    "computer control",
    "gui automation",
    "计算机操作",
    "桌面自动化",
    "桌面操作",
]

# 类别英文别名:BM25/名称匹配里的类别是中文,英文查询(如 "computer_use")
# 无法命中,为常用类别补英文检索词,让"按分类搜"也能命中该类工具。
_CATEGORY_EN_ALIASES: dict[str, list[str]] = {
    "计算机操作": [
        "computer_use",
        "computer use",
        "desktop automation",
        "computer control",
        "gui automation",
    ],
    "WebUI": [
        "webui",
        "web ui",
        "interface",
        "component",
        "ui",
    ],
}


def _build_extended_keywords() -> dict[str, list[str]]:
    """从扩展工具对象动态构建关键词映射(避免硬编码字符串)。"""
    from .fs import ConvertToMarkdown
    from .shell import search_files_with_everything
    from .computer_use import (
        cu_screenshot,
        cu_mouse_move,
        cu_mouse_click,
        cu_mouse_double_click,
        cu_mouse_drag,
        cu_mouse_scroll,
        cu_keyboard_type,
        cu_keyboard_type_unicode,
        cu_keyboard_press,
        cu_keyboard_key_down,
        cu_keyboard_key_up,
        cu_locate_on_screen,
        cu_get_elements,
        cu_find_element,
        cu_interact,
    )
    from .multi_agent.tools import (
        subagent_create,
        subagent_send_to_child,
        subagent_close,
        subagent_check_result,
        subagent_list_tasks,
        subagent_discuss,
        subagent_list_definitions,
        subagent_get_definition,
    )
    from .todolist.tools import (
        todolist_create,
        todolist_update,
        todolist_clear,
        todolist_cancel,
        todolist_list,
    )
    from .monitor.tools import (
        monitor_start,
        monitor_stop,
        monitor_list,
        monitor_output,
        monitor_screen,
        monitor_input,
        monitor_get_matched,
        monitor_update_pattern,
    )
    from .session.tools import (
        session_list,
        session_detail,
        session_delete,
        session_update_title,
    )
    from .session.recall import recall_history, get_history_range
    from .session.notes import (
        session_note_add,
        session_note_update,
        session_note_delete,
        session_note_list,
        session_note_get,
    )
    from .scheduler.tools import (
        schedule_create,
        schedule_list,
        schedule_update,
        schedule_remove,
        schedule_toggle,
    )
    from .mcp.tools import (
        mcp_add_server,
        mcp_remove_server,
        mcp_toggle_server,
        mcp_list_servers,
    )
    from .security.tools import (
        read_llm_safe_prompt,
        write_llm_safe_prompt,
        edit_llm_safe_prompt,
        clear_llm_safe_prompt,
    )
    from .hooks.tools import hook_read, hook_add, hook_remove
    from .docker.tools import (
        DockerCreate,
        DockerExec,
        DockerStart,
        DockerStop,
        DockerRemove,
        DockerList,
        DockerPull,
        DockerSearch,
        DockerImages,
        DockerRemoveImage,
        DockerBuild,
    )
    from .sleep import sleep_timer, wait
    from .media import ReadMedia, GenerateImage
    from .ask import AskUserQuestion
    from .notify import push_notification
    from .tts.tools import text_to_speech
    from .web_browse.tools import (
        browser_start,
        browser_connect,
        browser_close,
        browser_navigate,
        browser_click,
        browser_type,
        browser_screenshot,
        browser_get_text,
        browser_evaluate,
        browser_get_html,
        browser_get_attribute,
        browser_get_elements,
        browser_wait,
        browser_scroll,
        browser_back,
        browser_forward,
        browser_reload,
        browser_get_url,
        browser_get_title,
        browser_toggle_mode,
        browser_press_key,
        browser_select_option,
        browser_check,
        browser_hover,
        browser_drag,
        browser_new_page,
        browser_close_page,
        browser_switch_page,
        browser_list_pages,
        browser_dblclick,
        browser_focus,
        browser_scroll_into_view,
        browser_key_down,
        browser_key_up,
        browser_keyboard_type,
        browser_insert_text,
        browser_get_value,
        browser_get_count,
        browser_get_box,
        browser_get_styles,
    )
    from .help import list_slash_commands, get_command_help, list_builtin_tools
    from .send_file import send_file
    from .wechat import (
        wechat_list_contacts,
        wechat_send_text,
        wechat_send_image,
        wechat_send_file,
    )
    from .knowledge.tools import (
        kg_add_entity,
        kg_add_relation,
        kg_add_alias,
        kg_update_entity,
        kg_delete_entity,
        kg_delete_relation,
        kg_merge_entities,
        kg_get_entity,
        kg_search,
        kg_neighbors,
        kg_path,
        kg_stats,
        kg_export,
        kg_list,
        kg_extract,
        kg_clear,
    )
    from .advisor import advisor_list, ask_advisor, investigate
    from .download.tools import (
        http_download,
        http_download_status,
        http_download_remove,
        m3u8_download,
        m3u8_download_status,
        m3u8_download_remove,
    )
    from .rag.tools import (
        rag_ingest,
        rag_search,
        rag_list_collections,
        rag_delete_collection,
        rag_set_desc,
        rag_evaluate,
    )
    from uniclaw.tools.a2a.tools import (
        a2a_send_task,
        a2a_add_agent,
        a2a_list_agents,
        a2a_submit_task,
        a2a_get_task,
        a2a_cancel_task,
    )
    from .ipython.tools import (
        ipython_start,
        ipython_inspect,
        ipython_vars,
        ipython_history,
        ipython_stop,
        ipython_list_kernels,
    )
    from .restart.tools import restart_agent
    from .lsp.tools import (
        lsp_status,
        lsp_start,
        lsp_stop,
        lsp_diagnostics,
        lsp_definition,
        lsp_hover,
        lsp_references,
        lsp_symbols,
    )

    # tool.name → 关键词列表(中英文+语义同义词)
    return {
        # ── 系统管理 ──
        restart_agent.name: [
            "重启",
            "重启进程",
            "重启服务",
            "重新启动",
            "restart",
            "reboot",
            "热重载",
            "应用配置生效",
            "进程管理",
        ],
        # ── LSP 语言智能 ──
        lsp_status.name: [
            "lsp",
            "language server",
            "语言服务器",
            "语言服务",
            "服务器状态",
            "lsp状态",
            "pyright",
            "类型检查服务",
        ],
        lsp_start.name: [
            "lsp",
            "启动语言服务器",
            "language server",
            "启动服务器",
            "pyright",
        ],
        lsp_stop.name: [
            "lsp",
            "停止语言服务器",
            "停止服务器",
            "关闭服务器",
            "释放服务器资源",
        ],
        lsp_diagnostics.name: [
            "lsp",
            "诊断",
            "类型错误",
            "类型检查",
            "静态检查",
            "检查错误",
            "语法错误",
            "errors",
            "warnings",
            "diagnostics",
            "pyright",
            "报错",
            "编译错误",
            "编辑器错误",
        ],
        lsp_definition.name: [
            "lsp",
            "definition",
            "定义",
            "跳转到定义",
            "goto definition",
            "符号定义",
            "查找定义",
            "去定义",
        ],
        lsp_hover.name: [
            "lsp",
            "hover",
            "类型信息",
            "类型签名",
            "悬停",
            "签名",
            "函数签名",
            "type",
            "hover info",
        ],
        lsp_references.name: [
            "lsp",
            "references",
            "引用",
            "查找引用",
            "谁在用它",
            "usage",
            "引用查找",
            "影响面",
        ],
        lsp_symbols.name: [
            "lsp",
            "symbols",
            "符号",
            "大纲",
            "outline",
            "文档结构",
            "类列表",
            "函数列表",
        ],
        # ── IPython ──
        ipython_start.name: [
            "ipython",
            "jupyter",
            "kernel",
            "内核",
            "启动内核",
            "python执行",
            "start kernel",
            "interactive python",
            "交互式python",
        ],
        ipython_inspect.name: [
            "ipython",
            "inspect",
            "变量",
            "查看变量",
            "检查",
            "类型",
            "variable",
            "type",
            "查看类型",
            "对象信息",
        ],
        ipython_vars.name: [
            "ipython",
            "variables",
            "变量列表",
            "命名空间",
            "namespace",
            "列出变量",
            "查看所有变量",
        ],
        ipython_history.name: [
            "ipython",
            "history",
            "历史",
            "执行历史",
            "历史记录",
            "代码历史",
            "command history",
            "执行记录",
        ],
        ipython_stop.name: [
            "ipython",
            "stop",
            "停止",
            "关闭内核",
            "shutdown",
            "释放资源",
            "stop kernel",
            "关闭kernel",
        ],
        ipython_list_kernels.name: [
            "ipython",
            "list kernels",
            "内核列表",
            "查看内核",
            "运行中的内核",
        ],
        # ── A2A ──
        a2a_send_task.name: [
            "a2a",
            "remote agent",
            "远程智能体",
            "控制电脑",
            "委托任务",
        ],
        a2a_add_agent.name: ["a2a", "add remote agent", "添加远程服务", "连接 A2A"],
        a2a_list_agents.name: [
            "a2a",
            "list remote agents",
            "外部智能体",
            "远程服务列表",
        ],
        a2a_submit_task.name: ["a2a", "async", "异步任务", "多轮对话", "继续远程对话"],
        a2a_get_task.name: ["a2a", "task status", "任务状态", "查询远程任务"],
        a2a_cancel_task.name: ["a2a", "cancel task", "取消远程任务"],
        ConvertToMarkdown.name: [
            "pdf",
            "PDF",
            "文档",
            "docx",
            "word",
            "pptx",
            "xlsx",
            "excel",
            "read document",
            "parse pdf",
            "read pdf",
            "markdown",
            "convert",
            "阅读文档",
            "文档转换",
        ],
        search_files_with_everything.name: [
            "everything",
            "文件搜索",
            "快速搜索",
            "es",
            "file search",
        ],
        cu_screenshot.name: [
            "截图",
            "屏幕",
            "screenshot",
            "截屏",
            "屏幕截图",
            "capture screen",
            *_CU_FAMILY_KEYWORDS,
        ],
        cu_mouse_move.name: [
            "鼠标移动", "mouse", "移动鼠标", "move mouse", "cursor",
            *_CU_FAMILY_KEYWORDS,
        ],
        cu_mouse_click.name: [
            "点击", "click", "鼠标点击", "单击", "tap",
            *_CU_FAMILY_KEYWORDS,
        ],
        cu_mouse_double_click.name: [
            "双击", "double click", "鼠标双击",
            *_CU_FAMILY_KEYWORDS,
        ],
        cu_mouse_drag.name: [
            "拖拽", "drag", "拖动", "鼠标拖拽", "drag and drop",
            *_CU_FAMILY_KEYWORDS,
        ],
        cu_mouse_scroll.name: [
            "滚动", "scroll", "滚轮", "鼠标滚动", "wheel",
            *_CU_FAMILY_KEYWORDS,
        ],
        cu_keyboard_type.name: [
            "输入",
            "type",
            "键盘输入",
            "打字",
            "input text",
            "typing",
            *_CU_FAMILY_KEYWORDS,
        ],
        cu_keyboard_type_unicode.name: [
            "unicode输入", "中文输入", "unicode type",
            *_CU_FAMILY_KEYWORDS,
        ],
        cu_keyboard_press.name: [
            "按键",
            "press",
            "键盘按键",
            "快捷键",
            "hotkey",
            "key press",
            *_CU_FAMILY_KEYWORDS,
        ],
        cu_keyboard_key_down.name: [
            "按下", "key down", "键盘按下",
            *_CU_FAMILY_KEYWORDS,
        ],
        cu_keyboard_key_up.name: [
            "松开", "key up", "键盘松开",
            *_CU_FAMILY_KEYWORDS,
        ],
        cu_locate_on_screen.name: [
            "定位",
            "locate",
            "屏幕定位",
            "查找图片",
            "find on screen",
            "template match",
            *_CU_FAMILY_KEYWORDS,
        ],
        cu_get_elements.name: [
            "UI元素",
            "元素列表",
            "控件",
            "按钮",
            "输入框",
            "get elements",
            "list elements",
            "UI tree",
            "accessibility",
            "交互元素",
            *_CU_FAMILY_KEYWORDS,
        ],
        cu_find_element.name: [
            "查找元素",
            "find element",
            "搜索控件",
            "查找控件",
            "定位元素",
            "search element",
            *_CU_FAMILY_KEYWORDS,
        ],
        cu_interact.name: [
            "操作元素",
            "点击元素",
            "interact",
            "click element",
            "invoke",
            "focus",
            "UI操作",
            "控件操作",
            *_CU_FAMILY_KEYWORDS,
        ],
        subagent_create.name: [
            "创建代理",
            "子代理",
            "sub agent",
            "create agent",
            "多智能体",
            "spawn agent",
        ],
        subagent_send_to_child.name: [
            "发送消息",
            "send message",
            "代理消息",
            "message agent",
        ],
        subagent_close.name: ["关闭代理", "close agent", "停止代理", "kill agent"],
        subagent_check_result.name: [
            "检查结果",
            "agent result",
            "代理结果",
            "check result",
        ],
        subagent_list_tasks.name: ["列出代理", "list agents", "代理列表", "代理任务"],
        subagent_discuss.name: [
            "讨论",
            "discuss",
            "代理讨论",
            "多代理讨论",
            "multi agent discuss",
        ],
        subagent_list_definitions.name: [
            "代理定义",
            "agent definitions",
            "可用代理",
            "available agents",
        ],
        subagent_get_definition.name: [
            "代理详情",
            "agent detail",
            "代理信息",
            "agent info",
            "子代理详情",
        ],
        todolist_create.name: [
            "创建任务",
            "待办",
            "todolist",
            "任务清单",
            "创建待办",
            "create task",
            "todo",
        ],
        todolist_update.name: [
            "更新任务",
            "更新待办",
            "完成任务",
            "update task",
            "complete task",
        ],
        todolist_clear.name: ["清除任务", "清空待办", "clear todolist", "clear tasks"],
        todolist_cancel.name: ["取消任务", "cancel todolist", "cancel task"],
        todolist_list.name: [
            "列出任务",
            "查看待办",
            "list todolist",
            "任务列表",
            "list tasks",
        ],
        monitor_start.name: [
            "启动监控",
            "monitor",
            "后台监控",
            "日志监控",
            "start monitor",
            "log monitor",
        ],
        monitor_stop.name: ["停止监控", "stop monitor"],
        monitor_list.name: ["列出监控", "monitor list", "监控列表"],
        monitor_output.name: ["监控输出", "monitor output", "查看日志", "view log"],
        monitor_screen.name: [
            "抓取屏幕",
            "屏幕内容",
            "终端画面",
            "capture screen",
            "查看终端",
        ],
        monitor_input.name: ["监控输入", "monitor input"],
        monitor_get_matched.name: ["匹配结果", "matched", "监控匹配", "grep monitor"],
        monitor_update_pattern.name: [
            "修改匹配",
            "更新模式",
            "update pattern",
            "change pattern",
            "修改监控",
        ],
        session_list.name: [
            "会话列表",
            "session list",
            "列出会话",
            "历史会话",
            "history",
        ],
        session_detail.name: ["会话详情", "session detail", "查看会话"],
        session_delete.name: ["删除会话", "delete session", "清除会话"],
        session_update_title.name: ["更新标题", "session title", "会话标题"],
        recall_history.name: [
            "回忆",
            "历史",
            "搜索历史",
            "recall",
            "history",
            "之前讨论",
            "归档",
            "旧消息",
            "历史消息",
        ],
        session_note_add.name: [
            "会话笔记",
            "笔记",
            "记笔记",
            "添加笔记",
            "保存笔记",
            "记录重要信息",
            "写遗言",
            "session note",
            "note add",
            "压缩前保存",
        ],
        session_note_update.name: [
            "更新笔记",
            "修改笔记",
            "编辑笔记",
            "session note update",
        ],
        session_note_delete.name: [
            "删除笔记",
            "移除笔记",
            "session note delete",
        ],
        session_note_list.name: [
            "笔记列表",
            "列出笔记",
            "查看笔记",
            "session note list",
        ],
        session_note_get.name: [
            "查看笔记内容",
            "笔记详情",
            "读取笔记",
            "session note get",
        ],
        get_history_range.name: [
            "历史范围",
            "历史消息范围",
            "history range",
            "消息序号",
            "历史区间",
        ],
        schedule_create.name: [
            "创建定时",
            "cron",
            "定时任务",
            "schedule",
            "计划任务",
            "timer",
            "periodic",
        ],
        schedule_list.name: ["定时列表", "list schedule", "定时任务列表"],
        schedule_update.name: ["修改定时", "update schedule", "更新定时", "修改action"],
        schedule_remove.name: [
            "删除定时",
            "remove schedule",
            "取消定时",
            "cancel schedule",
        ],
        schedule_toggle.name: ["切换定时", "toggle schedule", "启用定时", "禁用定时"],
        mcp_add_server.name: [
            "添加MCP",
            "MCP服务器",
            "add MCP",
            "添加工具服务",
            "tool server",
        ],
        mcp_remove_server.name: ["删除MCP", "remove MCP", "移除MCP"],
        mcp_toggle_server.name: ["切换MCP", "toggle MCP", "启用MCP", "禁用MCP"],
        mcp_list_servers.name: ["MCP列表", "list MCP", "MCP服务器列表"],
        read_llm_safe_prompt.name: [
            "安全提示",
            "safe prompt",
            "读取安全规则",
            "security rules",
        ],
        write_llm_safe_prompt.name: ["写入安全", "write safe prompt"],
        edit_llm_safe_prompt.name: ["编辑安全", "edit safe prompt"],
        clear_llm_safe_prompt.name: ["清除安全", "clear safe prompt"],
        hook_read.name: ["读取钩子", "hook", "查看钩子", "读取hook", "read hook"],
        hook_add.name: ["添加钩子", "add hook", "创建钩子", "create hook"],
        hook_remove.name: ["删除钩子", "remove hook", "移除钩子"],
        DockerCreate.name: [
            "Docker",
            "容器",
            "container",
            "创建容器",
            "docker create",
        ],
        DockerExec.name: [
            "执行命令",
            "docker exec",
            "容器执行",
            "运行代码",
            "run code",
            "execute code",
        ],
        DockerStart.name: ["启动容器", "docker start", "重启容器", "restart"],
        DockerStop.name: ["停止容器", "docker stop"],
        DockerRemove.name: ["删除容器", "docker rm", "移除容器"],
        DockerList.name: ["容器列表", "docker ps", "列出容器"],
        DockerPull.name: ["拉取镜像", "docker pull", "下载镜像"],
        DockerSearch.name: [
            "搜索镜像",
            "docker search",
            "查找镜像",
            "镜像搜索",
            "image",
            "search image",
        ],
        DockerImages.name: ["镜像列表", "docker images", "查看镜像"],
        DockerRemoveImage.name: ["删除镜像", "docker rmi", "移除镜像"],
        DockerBuild.name: ["构建镜像", "docker build", "编译镜像"],
        sleep_timer.name: ["睡眠", "sleep", "等待", "定时器", "wait", "delay", "timer"],
        wait.name: ["等待", "wait", "延迟", "delay"],
        ReadMedia.name: [
            "图片",
            "media",
            "多媒体",
            "媒体",
            "读取图片",
            "视频",
            "音频",
            "image",
            "photo",
            "picture",
            "video",
            "audio",
            "read image",
            "OCR",
            "识别图片",
            "图片识别",
            "看图",
            "读图",
            "analyze image",
            "image recognition",
            "text recognition",
            "extract text",
        ],
        GenerateImage.name: [
            "生成图片",
            "生图",
            "AI画图",
            "图片生成",
            "画图",
            "生成",
            "generate image",
            "create image",
            "AI image",
            "image generation",
            "draw",
            "painting",
            "illustration",
            "图片创作",
        ],
        AskUserQuestion.name: [
            "询问用户",
            "ask user",
            "用户问题",
            "确认",
            "confirm",
            "question",
            "用户选择",
            "让用户决定",
            "问需求",
            "确认需求",
            "用户偏好",
        ],
        push_notification.name: [
            "通知",
            "notification",
            "推送通知",
            "桌面通知",
            "push notify",
        ],
        # Web Browse 工具(都带 browser 关键词)
        browser_start.name: [
            "browser",
            "启动浏览器",
            "browser start",
            "打开浏览器",
            "start browser",
            "playwright",
            "open browser",
        ],
        browser_connect.name: [
            "browser",
            "连接浏览器",
            "连接已有浏览器",
            "远程调试",
            "CDP",
            "remote debugging",
            "connect browser",
            "chrome remote-debugging-port",
            "接管浏览器",
            "复用登录状态",
        ],
        browser_close.name: [
            "browser",
            "关闭浏览器",
            "browser close",
            "停止浏览器",
            "stop browser",
            "quit browser",
        ],
        browser_navigate.name: [
            "browser",
            "导航",
            "navigate",
            "打开网页",
            "goto",
            "访问网址",
            "open url",
            "go to url",
        ],
        browser_click.name: [
            "browser",
            "浏览器点击",
            "browser click",
            "网页点击",
            "点击链接",
            "点击按钮",
            "click element",
        ],
        browser_type.name: [
            "browser",
            "浏览器输入",
            "browser type",
            "网页输入",
            "填写表单",
            "输入文本",
            "input text",
            "fill form",
        ],
        browser_screenshot.name: [
            "browser",
            "网页截图",
            "browser screenshot",
            "页面截图",
            "capture page",
            "take screenshot",
        ],
        browser_get_text.name: [
            "browser",
            "获取网页文本",
            "get text",
            "提取文本",
            "网页内容",
            "page text",
            "extract text",
        ],
        browser_get_elements.name: [
            "browser",
            "获取元素",
            "get elements",
            "页面元素",
            "网页元素",
            "可交互元素",
            "interactive elements",
            "元素列表",
            "DOM元素",
            "查找元素",
            "find element",
            "元素选择器",
            "selector",
            "定位元素",
            "locate element",
            "页面结构",
            "page structure",
            "navigate",
            "导航元素",
            "网页结构",
        ],
        browser_evaluate.name: [
            "browser",
            "执行JS",
            "evaluate",
            "运行JavaScript",
            "执行脚本",
            "run js",
            "execute script",
        ],
        browser_get_html.name: [
            "browser",
            "获取HTML",
            "get html",
            "网页源码",
            "page source",
            "page html",
            "网页内容",
        ],
        browser_get_attribute.name: [
            "browser",
            "获取属性",
            "get attribute",
            "元素属性",
            "element attribute",
        ],
        browser_wait.name: [
            "browser",
            "等待元素",
            "wait",
            "等待加载",
            "wait for element",
            "等待页面",
            "wait load",
        ],
        browser_scroll.name: [
            "browser",
            "滚动页面",
            "scroll page",
            "页面滚动",
            "scroll down",
            "scroll up",
        ],
        browser_back.name: ["browser", "浏览器后退", "back", "后退", "go back"],
        browser_forward.name: [
            "browser",
            "浏览器前进",
            "forward",
            "前进",
            "go forward",
        ],
        browser_reload.name: ["browser", "刷新页面", "reload", "刷新", "refresh page"],
        browser_get_url.name: [
            "browser",
            "获取URL",
            "get url",
            "当前网址",
            "current url",
            "页面地址",
        ],
        browser_get_title.name: [
            "browser",
            "获取标题",
            "get title",
            "页面标题",
            "page title",
        ],
        browser_toggle_mode.name: [
            "browser",
            "切换模式",
            "toggle mode",
            "显示浏览器",
            "隐藏浏览器",
            "有头模式",
            "无头模式",
            "headed",
            "headless",
        ],
        browser_press_key.name: [
            "browser",
            "浏览器按键",
            "browser key",
            "页面按键",
            "press key",
            "键盘操作",
        ],
        browser_select_option.name: [
            "browser",
            "选择选项",
            "select",
            "下拉框",
            "dropdown",
            "select option",
        ],
        browser_check.name: [
            "browser",
            "勾选",
            "check",
            "复选框",
            "checkbox",
            "勾选框",
        ],
        browser_hover.name: ["browser", "悬停", "hover", "鼠标悬停", "mouse over"],
        browser_drag.name: ["browser", "拖拽元素", "drag element", "拖动元素", "拖放"],
        browser_dblclick.name: [
            "browser",
            "双击",
            "double click",
            "dblclick",
            "双击元素",
        ],
        browser_focus.name: ["browser", "聚焦", "focus", "聚焦元素", "元素聚焦"],
        browser_scroll_into_view.name: [
            "browser",
            "滚动到元素",
            "scroll into view",
            "显示元素",
            "滚动可见",
        ],
        browser_key_down.name: ["browser", "按住按键", "key down", "按住键", "keydown"],
        browser_key_up.name: ["browser", "松开按键", "key up", "松开键", "keyup"],
        browser_keyboard_type.name: [
            "browser",
            "键盘输入",
            "keyboard type",
            "真实按键",
            "逐字输入",
            "按键输入",
        ],
        browser_insert_text.name: [
            "browser",
            "插入文本",
            "insert text",
            "快速填充",
            "文本插入",
        ],
        browser_get_value.name: [
            "browser",
            "获取值",
            "get value",
            "表单值",
            "input value",
            "输入框值",
        ],
        browser_get_count.name: [
            "browser",
            "元素数量",
            "get count",
            "统计元素",
            "count elements",
            "匹配数量",
        ],
        browser_get_box.name: [
            "browser",
            "边界框",
            "bounding box",
            "元素位置",
            "元素尺寸",
            "元素大小",
            "get box",
        ],
        browser_get_styles.name: [
            "browser",
            "计算样式",
            "computed styles",
            "get styles",
            "CSS样式",
            "元素样式",
        ],
        # 页面管理工具
        browser_new_page.name: [
            "browser",
            "新建页面",
            "new page",
            "新标签页",
            "new tab",
            "打开新页面",
        ],
        browser_close_page.name: [
            "browser",
            "关闭页面",
            "close page",
            "关闭标签页",
            "close tab",
        ],
        browser_switch_page.name: [
            "browser",
            "切换页面",
            "switch page",
            "切换标签页",
            "switch tab",
        ],
        browser_list_pages.name: [
            "browser",
            "页面列表",
            "list pages",
            "标签页列表",
            "列出页面",
            "所有页面",
        ],
        # 帮助工具
        list_slash_commands.name: [
            "命令列表",
            "斜杠命令",
            "slash commands",
            "list commands",
            "帮助",
            "help",
            "命令帮助",
            "可用命令",
            "what commands",
        ],
        get_command_help.name: [
            "命令帮助",
            "命令用法",
            "command help",
            "命令详情",
            "命令说明",
            "how to use",
            "怎么用",
            "用法",
        ],
        list_builtin_tools.name: [
            "内置工具",
            "工具列表",
            "工具名",
            "builtin tools",
            "tool names",
            "all tools",
            "所有工具",
            "插件重名",
            "重名检测",
        ],
        # TTS 工具
        text_to_speech.name: [
            "tts",
            "语音合成",
            "文本转语音",
            "text to speech",
            "朗读",
            "语音",
            "说话",
            "播放语音",
            "音频生成",
            "voice",
        ],
        send_file.name: [
            "发送文件",
            "send file",
            "文件发送",
            "下载文件",
            "download file",
            "提供文件",
            "文件下载",
            "显示文件",
            "展示文件",
            "显示文档",
            "show file",
            "show document",
            "展示内容",
            "直接显示",
            "预览文件",
            "文档显示",
            "显示计划书",
        ],
        # 微信工具
        wechat_list_contacts.name: [
            "微信",
            "wechat",
            "微信列表",
            "微信号",
            "可用微信",
            "微信账号",
            "机器人列表",
            "bot list",
            "联系人",
            "contacts",
            "微信联系人",
        ],
        wechat_send_text.name: [
            "微信",
            "wechat",
            "发消息",
            "send message",
            "微信消息",
            "发送文字",
            "send text",
            "微信文字",
            "微信发送",
        ],
        wechat_send_image.name: [
            "微信",
            "wechat",
            "发图片",
            "send image",
            "微信图片",
            "发送图片",
            "微信发图",
            "wechat image",
        ],
        wechat_send_file.name: [
            "微信",
            "wechat",
            "发文件",
            "send file to",
            "微信文件",
            "发送文件到",
            "微信发送文件",
            "wechat file",
        ],
        # 知识图谱工具
        kg_add_entity.name: [
            "知识图谱",
            "添加实体",
            "knowledge graph",
            "add entity",
            "创建实体",
            "新建实体",
            "实体",
            "entity",
        ],
        kg_add_relation.name: [
            "添加关系",
            "知识图谱",
            "add relation",
            "创建关系",
            "关联实体",
            "关系",
            "relation",
        ],
        kg_add_alias.name: [
            "别名",
            "alias",
            "实体别名",
            "添加别名",
            "add alias",
            "知识图谱",
        ],
        kg_search.name: [
            "搜索实体",
            "知识图谱",
            "search entity",
            "search knowledge",
            "查找实体",
            "图谱搜索",
        ],
        kg_neighbors.name: [
            "邻居",
            "neighbors",
            "知识图谱",
            "关联实体",
            "遍历",
            "traverse",
            "图谱遍历",
        ],
        kg_path.name: [
            "路径",
            "path",
            "知识图谱",
            "实体路径",
            "find path",
            "最短路径",
            "图谱路径",
        ],
        kg_stats.name: ["图谱统计", "knowledge stats", "知识图谱", "图谱信息"],
        kg_export.name: [
            "导出图谱",
            "export knowledge",
            "知识图谱",
            "可视化",
            "visualize",
            "图谱导出",
        ],
        kg_extract.name: [
            "提取实体",
            "extract entities",
            "知识图谱",
            "自动提取",
            "AI提取",
            "实体提取",
            "关系提取",
        ],
        kg_list.name: ["列出实体", "list entities", "知识图谱", "图谱列表", "实体列表"],
        kg_get_entity.name: [
            "实体详情",
            "entity detail",
            "知识图谱",
            "查看实体",
            "实体信息",
        ],
        kg_update_entity.name: ["更新实体", "update entity", "知识图谱", "修改实体"],
        kg_delete_entity.name: ["删除实体", "delete entity", "知识图谱", "移除实体"],
        kg_delete_relation.name: [
            "删除关系",
            "delete relation",
            "知识图谱",
            "移除关系",
        ],
        kg_merge_entities.name: [
            "合并实体",
            "merge entities",
            "知识图谱",
            "实体合并",
            "去重",
            "实体去重",
            "deduplicate entity",
        ],
        kg_clear.name: [
            "清空图谱",
            "clear knowledge",
            "知识图谱",
            "清除图谱",
            "重置图谱",
        ],
        advisor_list.name: [
            "顾问模型",
            "advisor",
            "咨询模型",
            "列出顾问",
            "list advisors",
            "大模型",
            "顾问列表",
            "AI模型列表",
            "高级模型",
        ],
        ask_advisor.name: [
            "问顾问",
            "咨询顾问",
            "ask advisor",
            "consult",
            "询问模型",
            "请教",
            "ask model",
            "顾问提问",
            "问方案",
            "怎么做",
            "技术方案",
            "AI分析",
        ],
        investigate.name: [
            "调查",
            "调查研究",
            "investigate",
            "侦察",
            "搜集信息",
            "调研",
            "查一下",
            "了解一下",
        ],
        http_download.name: [
            "下载",
            "download",
            "下载文件",
            "HTTP下载",
            "HTTPS下载",
            "文件下载",
            "download file",
            "http download",
            "下载链接",
            "多线程下载",
            "断点续传",
            "限速下载",
            "URL下载",
        ],
        http_download_status.name: [
            "下载状态",
            "download status",
            "下载进度",
            "查看下载",
            "暂停下载",
            "恢复下载",
            "取消下载",
        ],
        http_download_remove.name: [
            "删除下载",
            "清理下载",
            "remove download",
            "delete download",
            "移除下载任务",
            "清除下载记录",
        ],
        # M3U8 下载工具
        m3u8_download.name: [
            "M3U8",
            "m3u8",
            "HLS",
            "hls",
            "m3u8下载",
            "视频流下载",
            "流媒体下载",
            "TS下载",
            "ts下载",
            "视频下载",
            "m3u8 download",
            "hls download",
            "stream download",
            "分片下载",
            "流视频",
            "m3u8 视频",
        ],
        m3u8_download_status.name: [
            "M3U8状态",
            "m3u8状态",
            "m3u8下载进度",
            "m3u8 download status",
            "查看m3u8",
            "暂停m3u8",
            "恢复m3u8",
            "取消m3u8",
        ],
        m3u8_download_remove.name: [
            "删除m3u8",
            "清理m3u8",
            "m3u8 remove",
            "移除m3u8任务",
            "清除m3u8记录",
        ],
        # RAG 工具
        rag_ingest.name: [
            "RAG",
            "导入文档",
            "向量数据库",
            "文档导入",
            "ingest",
            "embedding",
            "文档入库",
            "知识库导入",
            "add documents",
            "index documents",
        ],
        rag_search.name: [
            "RAG",
            "语义检索",
            "向量检索",
            "文档检索",
            "semantic search",
            "vector search",
            "搜索文档",
            "search documents",
            "知识库检索",
            "相似搜索",
        ],
        rag_list_collections.name: [
            "RAG",
            "集合列表",
            "list collections",
            "向量集合",
            "RAG列表",
        ],
        rag_delete_collection.name: [
            "RAG",
            "删除集合",
            "delete collection",
            "清除集合",
            "移除集合",
        ],
        rag_set_desc.name: [
            "RAG",
            "设置描述",
            "set description",
            "集合描述",
            "collection description",
            "修改描述",
        ],
        rag_evaluate.name: [
            "RAG",
            "评估",
            "效果评估",
            "检索评估",
            "命中率",
            "MRR",
            "评测",
            "evaluate",
            "eval",
            "评估检索",
            "RAG评测",
        ],
    }


def _build_tool_categories() -> dict[str, str]:
    """从扩展工具对象动态构建类别映射(避免硬编码字符串)。"""
    from .fs import ConvertToMarkdown
    from .shell import search_files_with_everything
    from .computer_use import (
        cu_screenshot,
        cu_mouse_move,
        cu_mouse_click,
        cu_mouse_double_click,
        cu_mouse_drag,
        cu_mouse_scroll,
        cu_keyboard_type,
        cu_keyboard_type_unicode,
        cu_keyboard_press,
        cu_keyboard_key_down,
        cu_keyboard_key_up,
        cu_locate_on_screen,
        cu_get_elements,
        cu_find_element,
        cu_interact,
    )
    from .multi_agent.tools import (
        subagent_create,
        subagent_send_to_child,
        subagent_close,
        subagent_check_result,
        subagent_list_tasks,
        subagent_discuss,
        subagent_list_definitions,
        subagent_get_definition,
    )
    from .todolist.tools import (
        todolist_create,
        todolist_update,
        todolist_clear,
        todolist_cancel,
        todolist_list,
    )
    from .monitor.tools import (
        monitor_start,
        monitor_stop,
        monitor_list,
        monitor_output,
        monitor_screen,
        monitor_input,
        monitor_get_matched,
        monitor_update_pattern,
    )
    from .session.tools import (
        session_list,
        session_detail,
        session_delete,
        session_update_title,
    )
    from .session.recall import recall_history, get_history_range
    from .session.notes import (
        session_note_add,
        session_note_update,
        session_note_delete,
        session_note_list,
        session_note_get,
    )
    from .scheduler.tools import (
        schedule_create,
        schedule_list,
        schedule_update,
        schedule_remove,
        schedule_toggle,
    )
    from .mcp.tools import (
        mcp_add_server,
        mcp_remove_server,
        mcp_toggle_server,
        mcp_list_servers,
    )
    from .security.tools import (
        read_llm_safe_prompt,
        write_llm_safe_prompt,
        edit_llm_safe_prompt,
        clear_llm_safe_prompt,
    )
    from .hooks.tools import hook_read, hook_add, hook_remove
    from .docker.tools import (
        DockerCreate,
        DockerExec,
        DockerStart,
        DockerStop,
        DockerRemove,
        DockerList,
        DockerPull,
        DockerSearch,
        DockerImages,
        DockerRemoveImage,
        DockerBuild,
    )
    from .sleep import sleep_timer, wait
    from .media import ReadMedia, GenerateImage
    from .ask import AskUserQuestion
    from .notify import push_notification
    from .tts.tools import text_to_speech
    from .web_browse.tools import (
        browser_start,
        browser_connect,
        browser_close,
        browser_navigate,
        browser_click,
        browser_type,
        browser_screenshot,
        browser_get_text,
        browser_evaluate,
        browser_get_html,
        browser_get_attribute,
        browser_get_elements,
        browser_wait,
        browser_scroll,
        browser_back,
        browser_forward,
        browser_reload,
        browser_get_url,
        browser_get_title,
        browser_toggle_mode,
        browser_press_key,
        browser_select_option,
        browser_check,
        browser_hover,
        browser_drag,
        browser_new_page,
        browser_close_page,
        browser_switch_page,
        browser_list_pages,
        browser_dblclick,
        browser_focus,
        browser_scroll_into_view,
        browser_key_down,
        browser_key_up,
        browser_keyboard_type,
        browser_insert_text,
        browser_get_value,
        browser_get_count,
        browser_get_box,
        browser_get_styles,
    )
    from .help import list_slash_commands, get_command_help, list_builtin_tools
    from .send_file import send_file
    from .wechat import (
        wechat_list_contacts,
        wechat_send_text,
        wechat_send_image,
        wechat_send_file,
    )
    from .knowledge.tools import (
        kg_add_entity,
        kg_add_relation,
        kg_add_alias,
        kg_update_entity,
        kg_delete_entity,
        kg_delete_relation,
        kg_merge_entities,
        kg_get_entity,
        kg_search,
        kg_neighbors,
        kg_path,
        kg_stats,
        kg_export,
        kg_list,
        kg_extract,
        kg_clear,
    )
    from .advisor import advisor_list, ask_advisor, investigate
    from .download.tools import (
        http_download,
        http_download_status,
        http_download_remove,
        m3u8_download,
        m3u8_download_status,
        m3u8_download_remove,
    )
    from .rag.tools import (
        rag_ingest,
        rag_search,
        rag_list_collections,
        rag_delete_collection,
        rag_set_desc,
        rag_evaluate,
    )
    from .ipython.tools import (
        ipython_start,
        ipython_inspect,
        ipython_vars,
        ipython_history,
        ipython_stop,
        ipython_list_kernels,
    )
    from .restart.tools import restart_agent
    from .lsp.tools import (
        lsp_status,
        lsp_start,
        lsp_stop,
        lsp_diagnostics,
        lsp_definition,
        lsp_hover,
        lsp_references,
        lsp_symbols,
    )

    # tool.name → 类别
    return {
        # ── 系统管理 ──
        restart_agent.name: "系统管理",
        # ── IPython ──
        # ipython_execute 是核心工具(常驻,无需搜索加载),不在扩展分类里
        ipython_start.name: "IPython",
        ipython_inspect.name: "IPython",
        ipython_vars.name: "IPython",
        ipython_history.name: "IPython",
        ipython_stop.name: "IPython",
        ipython_list_kernels.name: "IPython",
        ConvertToMarkdown.name: "文件系统",
        search_files_with_everything.name: "Shell",
        cu_screenshot.name: "计算机操作",
        cu_mouse_move.name: "计算机操作",
        cu_mouse_click.name: "计算机操作",
        cu_mouse_double_click.name: "计算机操作",
        cu_mouse_drag.name: "计算机操作",
        cu_mouse_scroll.name: "计算机操作",
        cu_keyboard_type.name: "计算机操作",
        cu_keyboard_type_unicode.name: "计算机操作",
        cu_keyboard_press.name: "计算机操作",
        cu_keyboard_key_down.name: "计算机操作",
        cu_keyboard_key_up.name: "计算机操作",
        cu_locate_on_screen.name: "计算机操作",
        cu_get_elements.name: "计算机操作",
        cu_find_element.name: "计算机操作",
        cu_interact.name: "计算机操作",
        subagent_create.name: "多智能体",
        subagent_send_to_child.name: "多智能体",
        subagent_close.name: "多智能体",
        subagent_check_result.name: "多智能体",
        subagent_list_tasks.name: "多智能体",
        subagent_discuss.name: "多智能体",
        subagent_list_definitions.name: "多智能体",
        subagent_get_definition.name: "多智能体",
        todolist_create.name: "任务清单",
        todolist_update.name: "任务清单",
        todolist_clear.name: "任务清单",
        todolist_cancel.name: "任务清单",
        todolist_list.name: "任务清单",
        monitor_start.name: "进程监控",
        monitor_stop.name: "进程监控",
        monitor_list.name: "进程监控",
        monitor_output.name: "进程监控",
        monitor_screen.name: "进程监控",
        monitor_input.name: "进程监控",
        monitor_get_matched.name: "进程监控",
        monitor_update_pattern.name: "进程监控",
        session_list.name: "会话管理",
        session_detail.name: "会话管理",
        session_delete.name: "会话管理",
        session_update_title.name: "会话管理",
        recall_history.name: "会话管理",
        get_history_range.name: "会话管理",
        session_note_add.name: "会话管理",
        session_note_update.name: "会话管理",
        session_note_delete.name: "会话管理",
        session_note_list.name: "会话管理",
        session_note_get.name: "会话管理",
        # ── LSP ──
        lsp_status.name: "LSP",
        lsp_start.name: "LSP",
        lsp_stop.name: "LSP",
        lsp_diagnostics.name: "LSP",
        lsp_definition.name: "LSP",
        lsp_hover.name: "LSP",
        lsp_references.name: "LSP",
        lsp_symbols.name: "LSP",
        schedule_create.name: "定时任务",
        schedule_list.name: "定时任务",
        schedule_update.name: "定时任务",
        schedule_remove.name: "定时任务",
        schedule_toggle.name: "定时任务",
        mcp_add_server.name: "MCP管理",
        mcp_remove_server.name: "MCP管理",
        mcp_toggle_server.name: "MCP管理",
        mcp_list_servers.name: "MCP管理",
        read_llm_safe_prompt.name: "安全管理",
        write_llm_safe_prompt.name: "安全管理",
        edit_llm_safe_prompt.name: "安全管理",
        clear_llm_safe_prompt.name: "安全管理",
        hook_read.name: "Hook管理",
        hook_add.name: "Hook管理",
        hook_remove.name: "Hook管理",
        DockerCreate.name: "Docker",
        DockerExec.name: "Docker",
        DockerStart.name: "Docker",
        DockerStop.name: "Docker",
        DockerRemove.name: "Docker",
        DockerList.name: "Docker",
        DockerPull.name: "Docker",
        DockerSearch.name: "Docker",
        DockerImages.name: "Docker",
        DockerRemoveImage.name: "Docker",
        DockerBuild.name: "Docker",
        sleep_timer.name: "睡眠/等待",
        wait.name: "睡眠/等待",
        ReadMedia.name: "媒体",
        GenerateImage.name: "媒体",
        AskUserQuestion.name: "用户交互",
        push_notification.name: "通知",
        # Web Browse 工具
        browser_start.name: "浏览器",
        browser_connect.name: "浏览器",
        browser_close.name: "浏览器",
        browser_navigate.name: "浏览器",
        browser_click.name: "浏览器",
        browser_type.name: "浏览器",
        browser_screenshot.name: "浏览器",
        browser_get_text.name: "浏览器",
        browser_evaluate.name: "浏览器",
        browser_get_html.name: "浏览器",
        browser_get_attribute.name: "浏览器",
        browser_get_elements.name: "浏览器",
        browser_wait.name: "浏览器",
        browser_scroll.name: "浏览器",
        browser_back.name: "浏览器",
        browser_forward.name: "浏览器",
        browser_reload.name: "浏览器",
        browser_get_url.name: "浏览器",
        browser_get_title.name: "浏览器",
        browser_toggle_mode.name: "浏览器",
        browser_press_key.name: "浏览器",
        browser_select_option.name: "浏览器",
        browser_check.name: "浏览器",
        browser_hover.name: "浏览器",
        browser_drag.name: "浏览器",
        browser_dblclick.name: "浏览器",
        browser_focus.name: "浏览器",
        browser_scroll_into_view.name: "浏览器",
        browser_key_down.name: "浏览器",
        browser_key_up.name: "浏览器",
        browser_keyboard_type.name: "浏览器",
        browser_insert_text.name: "浏览器",
        browser_get_value.name: "浏览器",
        browser_get_count.name: "浏览器",
        browser_get_box.name: "浏览器",
        browser_get_styles.name: "浏览器",
        # 页面管理工具
        browser_new_page.name: "浏览器",
        browser_close_page.name: "浏览器",
        browser_switch_page.name: "浏览器",
        browser_list_pages.name: "浏览器",
        # 帮助工具
        list_slash_commands.name: "帮助",
        get_command_help.name: "帮助",
        list_builtin_tools.name: "帮助",
        # TTS 工具
        text_to_speech.name: "TTS",
        send_file.name: "文件",
        # 微信工具
        wechat_list_contacts.name: "微信",
        wechat_send_text.name: "微信",
        wechat_send_image.name: "微信",
        wechat_send_file.name: "微信",
        # 知识图谱工具
        kg_add_entity.name: "知识图谱",
        kg_add_relation.name: "知识图谱",
        kg_add_alias.name: "知识图谱",
        kg_update_entity.name: "知识图谱",
        kg_delete_entity.name: "知识图谱",
        kg_delete_relation.name: "知识图谱",
        kg_merge_entities.name: "知识图谱",
        kg_get_entity.name: "知识图谱",
        kg_search.name: "知识图谱",
        kg_neighbors.name: "知识图谱",
        kg_path.name: "知识图谱",
        kg_stats.name: "知识图谱",
        kg_export.name: "知识图谱",
        kg_list.name: "知识图谱",
        kg_extract.name: "知识图谱",
        kg_clear.name: "知识图谱",
        # 顾问工具
        advisor_list.name: "顾问",
        ask_advisor.name: "顾问",
        investigate.name: "顾问",
        http_download.name: "下载",
        http_download_status.name: "下载",
        http_download_remove.name: "下载",
        m3u8_download.name: "下载",
        m3u8_download_status.name: "下载",
        m3u8_download_remove.name: "下载",
        # RAG 工具
        rag_ingest.name: "RAG",
        rag_search.name: "RAG",
        rag_list_collections.name: "RAG",
        rag_delete_collection.name: "RAG",
        rag_set_desc.name: "RAG",
        rag_evaluate.name: "RAG",
    }


# ── 注册表 ──────────────────────────────────────────────────


@dataclass
class ToolEntry:
    tool: Tool
    keywords: list[str]
    category: str


# ── 名称匹配(与 BM25 混合排序) ──────────────────────────────


def _norm_name(s: str) -> str:
    """归一化名称: 忽略大小写/下划线/连字符/空格差异。

    >>> _norm_name("DockerSearch") == _norm_name("docker_search") == _norm_name("docker search")
    True
    """
    return re.sub(r"[\s_\-]+", "", s or "").lower()


def _name_match_tier(query: str, name: str) -> int:
    """计算查询词与工具名的匹配层级。

    层级(高到低):
      3 = 精确匹配 — 查询词与工具名归一化后完全相等
      2 = 前缀匹配 — 一方是另一方的前缀
      1 = 子串匹配 — 一方包含另一方(也覆盖"长查询句中嵌入工具名"的情况)
      0 = 无名称匹配

    归一化让 "DockerSearch" / "docker_search" / "docker search" 视为同一查询,
    命中 DockerSearch 而不是 kg_search(后者仅因分词出 "search" 而蹭分)。
    过短的查询词(len < 3)不做前缀/子串匹配,避免 "to" 之类噪声命中一大片。
    """
    qn = _norm_name(query)
    nn = _norm_name(name)
    if not qn or not nn:
        return 0
    if qn == nn:
        return 3
    if len(qn) < 3:
        return 0
    if nn.startswith(qn) or qn.startswith(nn):
        return 2
    if qn in nn or nn in qn:
        return 1
    return 0


def _keyword_match_tier(query: str, keywords: list[str]) -> int:
    """查询词与某条检索词归一化后完全一致时返回 3,否则 0。

    只做精确匹配:前缀/子串会把 "text" 之类短检索词蹭进 "text_to_speech"
    查询,重新引入噪声。精确匹配让 "computer_use" 命中带同名检索词的 cu_* 家族。
    """
    qn = _norm_name(query)
    if not qn or len(qn) < 3:
        return 0
    for kw in keywords or ():
        if qn == _norm_name(kw):
            return 3
    return 0


def _category_match_tier(query: str, category: str) -> int:
    """查询词与类别(或其英文别名)归一化后完全一致时返回 3,否则 0。

    类别多为中文("计算机操作"),英文查询 "computer_use" 靠别名对齐,
    使"按分类搜"也能命中该类工具。
    """
    qn = _norm_name(query)
    if not qn or len(qn) < 3:
        return 0
    if qn == _norm_name(category):
        return 3
    for alias in _CATEGORY_EN_ALIASES.get(category, ()):
        if qn == _norm_name(alias):
            return 3
    return 0


def _entry_match_tier(query: str, name: str, keywords: list[str], category: str) -> int:
    """名称 / 检索词 / 类别别名三层取最高匹配层级。"""
    t = _name_match_tier(query, name)
    if t >= 3:
        return t
    return max(t, _keyword_match_tier(query, keywords), _category_match_tier(query, category))


class ToolRegistry:
    """工具注册表 — 管理核心工具和扩展工具的发现与加载。"""

    _instance: Optional["ToolRegistry"] = None

    def __init__(self):
        self._entries: dict[str, ToolEntry] = {}
        self._core_names: set[str] = set()
        self._bm25: Optional[BM25Okapi] = None
        self._bm25_keys: list[str] = []  # 与 BM25 矩阵对齐的工具名列表
        self._bm25_corpus: list[list[str]] = []

    @classmethod
    def get_instance(cls) -> "ToolRegistry":
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    def register(
        self,
        tool: Tool,
        keywords: list[str],
        category: str,
        is_core: bool = False,
    ):
        """注册工具到注册表。"""
        self._entries[tool.name] = ToolEntry(
            tool=tool, keywords=keywords, category=category
        )
        if is_core:
            self._core_names.add(tool.name)
        # 标记需要重建 BM25 索引
        self._bm25 = None

    def unregister(self, *names: str):
        """从注册表中移除一个或多个工具。"""
        for name in names:
            self._entries.pop(name, None)
        self._bm25 = None

    def clear_bm25(self):
        """标记 BM25 索引需要重建。"""
        self._bm25 = None

    def _build_bm25(self):
        """构建 BM25 索引。"""
        self._bm25_keys = []
        self._bm25_corpus = []
        for name, entry in self._entries.items():
            if name in self._core_names:
                continue  # 核心工具不需要搜索
            # 构建文档:工具名 + 描述 + 关键词 + 类别(含英文别名)
            cat_alias = " ".join(_CATEGORY_EN_ALIASES.get(entry.category, ()))
            doc = (
                f"{name} {entry.tool.description} {' '.join(entry.keywords)} "
                f"{entry.category} {cat_alias}"
            )
            tokens = _tokenize(doc)
            self._bm25_keys.append(name)
            self._bm25_corpus.append(tokens)
        if self._bm25_corpus:
            self._bm25 = BM25Okapi(self._bm25_corpus)
        else:
            self._bm25 = None

    def search(self, query: str, top_k: int = 10) -> list[ToolEntry]:
        """混合检索: 工具名/检索词/类别精确匹配优先,BM25 关键词检索兜底。

        纯 BM25 的局限: 分词会把 "DockerSearch" 拆成 docker/search,
        "search" 又是 kg_search/rag_search 等工具的通用词,导致精确工具名查询
        混入大量无关命中。因此先按匹配分层(名称精确/前缀/子串 + 检索词/类别精确),
        层内再用 BM25 分排序;一旦存在"真命中"(分层命中且 BM25>0),丢弃纯 BM25 弱命中。
        无命中时(如中文同义词 "截图")仍走纯 BM25,保留按关键词找同义工具的能力。
        名称蹭边但内容无关(分层>0 且 BM25=0)不视为真命中,避免误丢内容相关的 BM25 结果。
        """
        if not self._entries:
            return []
        if self._bm25 is None:
            self._build_bm25()
        if self._bm25 is None:
            return []

        query_tokens = _tokenize(query)
        scores = self._bm25.get_scores(query_tokens)

        tiers: dict[str, int] = {}
        for name in self._bm25_keys:
            entry = self._entries[name]
            tiers[name] = _entry_match_tier(
                query, name, entry.keywords, entry.category
            )

        # 真命中 = 分层命中且文档里确有相关词元;仅名字蹭边不算
        has_real_hit = False
        for name, score in zip(self._bm25_keys, scores):
            if tiers[name] > 0 and score > 0:
                has_real_hit = True
                break

        scored: list[tuple[int, float, str]] = []
        for name, score in zip(self._bm25_keys, scores):
            tier = tiers[name]
            if tier > 0:
                scored.append((tier, score, name))
            elif has_real_hit:
                continue  # 有真命中时,丢弃纯 BM25 噪声
            elif score <= 0:
                continue
            else:
                scored.append((tier, score, name))

        # 层级优先(精确 > 前缀 > 子串),同层按 BM25 分排序
        scored.sort(key=lambda x: (-x[0], -x[1]))
        return [self._entries[name] for _, _, name in scored[:top_k]]

    def get_all_entries(self) -> dict[str, ToolEntry]:
        """获取所有注册的工具条目。"""
        return dict(self._entries)

    def resolve_tools(self, names: list) -> list:
        """将工具名/Tool对象混合列表解析为 Tool 对象列表。未找到的工具会被跳过并记录警告。"""
        resolved = []
        for item in names:
            if not isinstance(item, str):
                resolved.append(item)
            elif item in self._entries:
                resolved.append(self._entries[item].tool)
            else:
                from uniclaw.utils.logger import get_logger

                get_logger("registry").warning(f"工具 '{item}' 未在注册表中找到,已忽略")
        return resolved

    def get_core_names(self) -> set[str]:
        """获取核心工具名集合。"""
        return set(self._core_names)


# ── 内置工具名查询(供插件加载时的重名检测) ──────────────────


def get_builtin_tool_names() -> set[str]:
    """返回内置工具名集合(核心 + 扩展),用于插件与内置工具的重名冲突检测。"""
    return set(CORE_TOOL_NAMES) | set(_build_extended_keywords().keys())


# ── 主 agent 专属扩展工具(子代理不可用) ─────────────────────

_parent_only_names: set[str] | None = None


def get_parent_only_tool_names() -> set[str]:
    """子代理不可用的"主 agent 专属"扩展工具名(全量)。

    这些扩展工具在 ``tools/__init__.py`` 的 ``get_tools(config)`` 里仅对
    主 agent(``not config.is_sub``)暴露,子代理一律不可见 —— 但它们仍全量
    注册在注册表中,``search_tools`` 能搜到。子代理直接调用或搜索到它们时,
    应提示"主 agent 专属工具",而不是误导性的"未启用/无权限"
    (后者会让 LLM 误以为配置/权限问题,尝试去启用或要权限)。

    从各模块的 ``get_all_tools()`` 动态汇总,避免硬编码工具名清单与
    modules 定义漂移;与 ``tools/__init__.py`` 的 ``if not config.is_sub:``
    分支保持单一事实来源。

    Returns:
        set[str]: 主 agent 专属扩展工具名集合(每次返回新集合,调用方可安全修改)。
    """
    global _parent_only_names
    if _parent_only_names is None:
        names: set[str] = set()
        # 延迟导入:避免模块加载期循环依赖;运行时这些模块必然已加载
        # (本身就是扩展工具注册来源),此处只是汇总工具名。
        from .plan import get_all_tools as plan_all
        from .todolist.tools import get_all_tools as todolist_all
        from .security.tools import get_all_tools as security_all
        from .hooks.tools import get_all_tools as hooks_all
        from .computer_use import get_all_tools as computer_use_all
        from .restart.tools import get_all_tools as restart_all

        for get_all in (
            plan_all,
            todolist_all,
            security_all,
            hooks_all,
            computer_use_all,
            restart_all,
        ):
            for t in get_all():
                # 工具都是 @tool 装饰的 Tool 对象,必有 name;
                # _tool_name 对漏装饰的裸函数给出点名报错,而非静默跳过
                names.add(_tool_name(t))
        _parent_only_names = names
    return set(_parent_only_names)


def is_parent_only_tool(name: str) -> bool:
    """工具是否为主 agent 专属(子代理不可用)。

    与 ``get_parent_only_tool_names()`` 同一份数据,只是提供单点判断接口。
    顶层工具执行(MultiAgent._execute_single_tool)与嵌套执行(IPython 里的
    tools.call)都必须走它 —— 两处各自实现容易改一处漏一处,那正是权限
    边界失效的典型成因。
    """
    return name in get_parent_only_tool_names()


def whitelist_of(task) -> set[str] | None:
    """取子代理的工具白名单(agent_def.tools 声明);非白名单返回 None。

    Args:
        task: AgentTask。只看它的 tool_whitelist 字段,用鸭子类型接收,
            避免这里反向依赖 agent 包。

    Returns:
        set[str] | None: 白名单副本;字段不是集合类型时返回 None(表示不限制)。
    """
    wl = getattr(task, "tool_whitelist", None)
    if isinstance(wl, (set, frozenset, list, tuple)):
        return set(wl)
    return None


# ── search_tools 元工具 ──────────────────────────────────────

MAX_LOADED_EXTENDED = 25  # 扩展工具最大加载数量
EXTENDED_TOOL_ENERGY_MAX = 30  # 扩展工具初始能量,每轮对话-1,被调用/搜索到恢复,为0时卸载
# 最近调用保护窗口: 淘汰时豁免最近 N 次调用里出现过的工具。
# 没有这层保护时,search_tools 的容量淘汰只看 MRU 尾部 —— 一旦后续又搜索/加载了
# 其他工具,刚用过的工具会被迅速挤到尾部并淘汰,紧邻的下一次调用就报"未加载"。
EXTENDED_TOOL_RECENT_PROTECT = 8


class ExtendedToolManager:
    """管理扩展工具的加载、能量和淘汰。

    能量机制:每个扩展工具有 EXTENDED_TOOL_ENERGY_MAX 点能量,
    每轮对话扣 1 点,被调用或搜索命中恢复满,归零自动卸载。

    最近调用保护:最近 EXTENDED_TOOL_RECENT_PROTECT 次调用里出现过的工具
    豁免容量淘汰,避免"刚用过就被淘汰"。能量淘汰仍按"N 轮无使用"兜底。
    """

    def __init__(self):
        self.loaded: list[str] = []  # MRU 顺序,最近使用在前
        self.energy: dict[str, int] = {}  # tool.name → 能量值
        self.pending_evicted: set[str] = set()  # 待清理的工具名
        self.pending_tools: list = []  # 待加载的 Tool 对象
        # 最近调用过的工具名(滑动窗口,最新在右)
        self.recent_uses: deque[str] = deque(maxlen=EXTENDED_TOOL_RECENT_PROTECT)

    # ── 查询 ──

    @property
    def loaded_names(self) -> set[str]:
        """当前已加载的扩展工具名集合。"""
        return set(self.loaded)

    @property
    def slot_count(self) -> int:
        """已占用的槽位数。"""
        return len(self.loaded)

    # ── 工具使用 ──

    def touch(self, tool: Tool | str):
        """工具被使用或搜索命中:移到 MRU 端、恢复满能量、记入最近调用窗口。

        传入 Tool 对象时同时加入待加载队列(新工具首次加载)。核心工具不参与能量管理。
        若该工具已被标记 pending_evicted(并行调用里搜索淘汰与实际使用撞车),
        取消淘汰 —— 刚用过的工具不能被随后的 apply() 卸载。
        """
        if isinstance(tool, str):
            name = tool
        else:
            name = tool.name
            if name not in self.loaded and name not in CORE_TOOL_NAMES:
                self.pending_tools.append(tool)
        if name in CORE_TOOL_NAMES:
            return
        # 刚用过 → 取消待淘汰。否则 apply() 会按 pending_evicted 把它从
        # name2tool 移除,下一次调用就报"扩展工具当前未加载"。
        self.pending_evicted.discard(name)
        # 记入最近调用窗口(同名去重后追加到右端,旧条目自然滑出)
        try:
            self.recent_uses.remove(name)
        except ValueError:
            pass
        self.recent_uses.append(name)
        try:
            self.loaded.remove(name)
        except ValueError:
            pass
        self.loaded.insert(0, name)
        self.energy[name] = EXTENDED_TOOL_ENERGY_MAX

    def is_recently_used(self, name: str) -> bool:
        """是否在最近 EXTENDED_TOOL_RECENT_PROTECT 次调用窗口内出现过。"""
        return name in self.recent_uses

    def pick_eviction_candidates(self, count: int) -> list[str]:
        """从 MRU 尾部挑选最多 count 个可淘汰工具,跳过最近调用窗口内的。

        返回的候选按"最久未用在前"排序;最近调用过的工具被豁免,
        因此实际返回数量可能少于 count(此时调用方应少加载,而不是强行淘汰)。
        """
        candidates: list[str] = []
        for name in reversed(self.loaded):  # 尾部 = 最久未用
            if self.is_recently_used(name):
                continue
            candidates.append(name)
            if len(candidates) >= count:
                break
        return candidates

    # ── 加载与淘汰 ──

    def evict(self, names: list[str]):
        """淘汰工具:从 loaded 移除,清理能量,标记待清理。"""
        for name in names:
            if name in self.loaded:
                self.loaded.remove(name)
            self.energy.pop(name, None)
            try:
                self.recent_uses.remove(name)
            except ValueError:
                pass
        self.pending_evicted.update(names)

    def drain_energy(self) -> list[str]:
        """每轮工具调用结束时调用:所有已加载工具能量-1,移除耗尽的工具。

        能量机制本身就是"N 轮无使用"(EXTENDED_TOOL_ENERGY_MAX 轮),
        最近调用窗口内的工具额外豁免 —— 能量耗尽但刚用过时保留最低能量,
        下一轮再判定,避免计时边界把刚用过的工具卸载。
        """
        exhausted = []
        for name in list(self.loaded):
            e = self.energy.get(name, EXTENDED_TOOL_ENERGY_MAX) - 1
            if e <= 0:
                if self.is_recently_used(name):
                    self.energy[name] = 1
                    continue
                exhausted.append(name)
            else:
                self.energy[name] = e
        if exhausted:
            self.evict(exhausted)
        return exhausted

    # ── 应用变更到工具列表 ──

    def apply(self, tools: list, name2tool: dict):
        """加载待发现工具,清理被淘汰的工具。由 agent 循环调用。"""
        # 先清理被淘汰的工具,再加载新工具,避免新工具被误删
        if self.pending_evicted:
            evicted = self.pending_evicted.copy()
            tools[:] = [t for t in tools if t.name not in evicted]
            for name in evicted:
                name2tool.pop(name, None)
            self.pending_evicted.clear()
        if self.pending_tools:
            for t in self.pending_tools:
                if t.name not in name2tool:
                    tools.append(t)
                    name2tool[t.name] = t
            self.pending_tools.clear()

    def restore_session(
        self,
        names: list[str],
        entries: dict[str, "ToolEntry"],
        name2tool: dict,
        tools: list,
        allowed: set[str],
    ):
        """从会话恢复扩展工具到工具列表。"""
        for name in names:
            if name not in name2tool:
                entry = entries.get(name)
                if entry and name in allowed:
                    tools.append(entry.tool)
                    name2tool[name] = entry.tool


@tool
async def search_tools(query: str, tool_runtime: ToolRuntime = None) -> str:
    """搜索可用的扩展工具。当你需要使用非常用工具时,先搜索再使用。
    搜索结果会自动加载到可用工具集中,下一轮即可调用。支持中英文关键词。
    优先使用工具名搜索(如 "screenshot"、"mouse_click")比用功能描述搜索更精准。

    加载机制(调用方必读,避免误判"工具不存在"):
    - 单次搜索最多返回约 10 条结果。大组工具(如知识图谱一整组十几个)
      一次搜不全,需用更具体的关键词拆多次搜索才能全部加载。
    - 扩展工具池是 LRU 淘汰: 加载新工具会淘汰同等数量"久未使用"的工具,
      跨轮调用时常需重新搜索加载先前用过的工具。
    - 因此"搜不到"不等于"工具不存在";大组工具未全部加载时直接调用会报
      "未启用/未加载",不是工具缺失 —— 先 search_tools 再调用,必要时多次搜索。
    - 子代理(你作为子智能体时)注意: 部分工具是主 agent 专属(todolist、
      hook、电脑操作 cu_*、重启等),搜索命中会提示"主 agent 专属工具,子代理
      不可用"。这不是配置错误,不要尝试启用 —— 需要时把请求交回父 agent 处理。

    Args:
        query: 搜索关键词,优先传入工具名,其次用功能描述(如 "screenshot"、"截图"、"定时任务")
    """
    config = tool_runtime.config
    # 搜索前自动刷新插件,确保新写入的插件文件能被搜到
    from uniclaw.tools.plugins import PluginManager

    await PluginManager.get_instance().refresh()

    registry = ToolRegistry.get_instance()
    results = registry.search(query)
    if not results:
        return f"未找到匹配 '{query}' 的工具。尝试其他关键词。"
    # 只保留当前允许的工具(由 run() 在启动时计算,包含模块启用状态和子代理白名单)
    task = config.current_agent
    mgr: ExtendedToolManager = task.extended_mgr
    _allowed = task.allowed_tools_set
    # 用户级插件是用户显式添加并已热加载的工具,始终可用。allowed_tools_set 在会话
    # 启动时冻结,不含会话中途新加的插件工具,因此插件工具不参与该集合的过滤。
    available = [
        e for e in results if e.tool.name in _allowed or e.category == PLUGIN_CATEGORY
    ]
    blocked = [e for e in results if e not in available]
    # 搜索命中但不可用的工具,附加各模块 get_tools 记录的原因(如未配置 embedding_model)
    unavailable_reasons = config.unavailable_tool_reasons or {}
    # 子代理搜索到"主 agent 专属"工具(如 todolist/hook/computer_use):
    # 它们不在子代理的 get_tools(config) 里,也不记录 unavailable_tool_reasons,
    # 命中时应明确提示"主 agent 专属",而不是误导的"未启用/无权限"。
    if config.is_sub and blocked:
        parent_only = get_parent_only_tool_names()
    else:
        parent_only = set()
    # 白名单子代理(agent_def.tools 声明的专用代理): 搜索到名单外的工具时
    # 明确提示"不在白名单内",并列出发配的工具,避免 LLM 反复重试不可用工具。
    # 无白名单(None)= 不限制(全集可用),不提示白名单限制 —— 这种子代理搜索到
    # 的工具除父专属/配置原因外本应可加载,进 blocked 只可能是上述两类(已处理)。
    raw_whitelist = task.tool_whitelist
    if isinstance(raw_whitelist, (set, frozenset, list, tuple)):
        whitelist: set[str] | None = set(raw_whitelist)
    else:
        whitelist = None

    def _format_blocked(entry) -> str:
        """格式化不可用工具行:优先给出最准确的不可用原因。

        顺序:配置原因(unavailable_tool_reasons) > 主 agent 专属(仅子代理) >
        子代理白名单外(含白名单列表,仅白名单子代理) > 兜底。
        """
        reason = unavailable_reasons.get(entry.tool.name)
        if reason:
            return f"- {entry.tool.name}: {reason}"
        if entry.tool.name in parent_only:
            return f"- {entry.tool.name}: 主 agent 专属工具,子代理不可用(需使用请交由父 agent 处理)"
        if whitelist is not None:
            allowed_list = ", ".join(sorted(whitelist))
            return (
                f"- {entry.tool.name}: 不在本子智能体声明的工具白名单内"
                f"(本子智能体仅允许: {allowed_list})"
            )
        return f"- {entry.tool.name}"
    # 为本次搜索命中的已加载工具恢复能量
    matched_names = {e.tool.name for e in available}
    for name in list(mgr.loaded):
        if name in matched_names:
            mgr.touch(name)
    # 过滤掉已加载的扩展工具
    # 插件工具可能被重新加载(文件编辑后),需要强制更新工具对象
    # 对于已加载的插件工具,检查 ToolRegistry 中的对象是否已更新
    plugin_entries = {
        e.tool.name: e for e in available if e.category == PLUGIN_CATEGORY
    }
    needs_update = []
    for name, entry in plugin_entries.items():
        if name in mgr.loaded_names:
            # 从注册表获取最新工具对象,与搜索结果比较
            registry_entry = registry._entries.get(name)
            if registry_entry and registry_entry.tool is not entry.tool:
                needs_update.append(name)
    if needs_update:
        mgr.evict(needs_update)
        # 直接同步更新:重新加载工具到 pending_tools
        for name in needs_update:
            entry = plugin_entries.get(name)
            if entry:
                mgr.touch(entry.tool)
    new_available = [e for e in available if e.tool.name not in mgr.loaded_names]
    if not new_available:
        if not available:
            if blocked:
                # 命中了但全部不可用 —— 首行必须说"命中 N 个但不可用",
                # 不能写"未找到匹配"(那会让 agent 误判为查询词没命中)
                lines = [f"命中 {len(blocked)} 个工具,但当前均不可用(具体原因见下):"]
                for entry in blocked:
                    lines.append(_format_blocked(entry))
                lines.append("尝试其他关键词,或先启用/配置上述工具。")
            else:
                lines = [f"未找到匹配 '{query}' 的工具。尝试其他关键词。"]
            return "\n".join(lines)
        # 所有匹配的工具都已加载
        for entry in available:
            mgr.touch(entry.tool.name)
        return f"匹配到 {len(available)} 个工具,均已加载: {', '.join(e.tool.name for e in available)}"
    # LRU 淘汰:计算可新增的数量(跳过最近调用过的工具,避免刚用过就被淘汰)
    slots_available = MAX_LOADED_EXTENDED - mgr.slot_count
    evicted_names: list[str] = []
    if slots_available <= 0:
        evict_count = min(len(new_available), mgr.slot_count)
        evicted_names = mgr.pick_eviction_candidates(evict_count)
        slots_available = len(evicted_names)
    elif len(new_available) > slots_available:
        evict_count = len(new_available) - slots_available
        evicted_names = mgr.pick_eviction_candidates(evict_count)
        slots_available += len(evicted_names)
    if evicted_names:
        # evict() 内部负责从 loaded 移除 + 清能量 + 压入 pending_evicted
        mgr.evict(evicted_names)
    # 只加载能放下的数量
    to_load = new_available[:slots_available]
    for entry in reversed(to_load):
        mgr.touch(entry.tool)
    # 生成结果消息
    lines = [f"找到 {len(to_load)} 个新工具(已加载到可用工具集):"]
    for entry in to_load:
        lines.append(f"- {entry.tool.name}: {entry.tool.description}")
    if evicted_names:
        lines.append(
            f"\n♻️ 已淘汰 {len(evicted_names)} 个久未使用的工具: {', '.join(evicted_names)}"
        )
    skipped_count = len(new_available) - len(to_load)
    if skipped_count > 0:
        lines.append(
            f"\n⚠️ 还有 {skipped_count} 个工具因上限({MAX_LOADED_EXTENDED})未加载,可通过再次搜索加载。"
        )
    if blocked:
        lines.append(f"\n以下 {len(blocked)} 个工具当前不可用(具体原因见下):")
        for entry in blocked:
            lines.append(_format_blocked(entry))
    return "\n".join(lines)


def get_tools() -> list:
    """获取 search_tools 元工具。"""
    return [search_tools]


# search_tools 是元工具,始终可用,不参与能量管理
CORE_TOOL_NAMES.add(search_tools.name)


async def get_registry_system_prompt(config=None) -> str:
    """生成扩展工具的系统提示词。"""
    from . import _ensure_registry

    await _ensure_registry()
    registry = ToolRegistry.get_instance()
    # 用户级插件由 PluginManager.refresh() 统一注册进注册表(分类"插件"),
    # 因此刷新后 entries 自然包含插件工具,无需额外合并。
    from uniclaw.tools.plugins import PluginManager

    await PluginManager.get_instance().refresh()
    entries = registry.get_all_entries()
    # 子代理只展示可用的扩展工具
    allowed = None
    if config and config.is_sub:
        allowed = config.current_agent.allowed_tools_set
    categories: dict[str, list[tuple[str, str]]] = {}
    for name, entry in entries.items():
        if name not in registry.get_core_names():
            if allowed is not None and name not in allowed:
                continue
            short_desc = entry.tool.description.split("。")[0].split(".")[0]
            categories.setdefault(entry.category, []).append((name, short_desc))
    if not categories:
        return ""
    cat_lines = []
    for cat, tools in categories.items():
        # 前5个显示 工具名(简短描述), 后续只显示工具名
        parts = [f"{name}({desc})" for name, desc in tools[:5]]
        parts.extend(name for name, _ in tools[5:])
        cat_lines.append(f"  - {cat}: {', '.join(parts)}")
    return (
        "# 扩展工具\n"
        f"你有 {search_tools.name} 工具可用于发现以下扩展工具(按需搜索加载):\n"
        + "\n".join(cat_lines)
        + f"\n⚠️ 重要规则:当需要使用上面列出的工具时,必须先调用 {search_tools.name} 搜索加载。"
        + "在搜索之前禁止说'我无法做到'、'我没有这个能力'、'我是文本AI'等拒绝性话语。"
    )


# ── 注册表初始化 ──────────────────────────────────────────────


def init_registry(all_tools: list[Tool]):
    """从全量工具列表初始化注册表。

    Args:
        all_tools: 所有工具的 Tool 对象列表
    """
    registry = ToolRegistry.get_instance()
    keywords_map = _build_extended_keywords()
    categories_map = _build_tool_categories()
    existing = registry.get_all_entries()
    for t in all_tools:
        # 插件工具已由 PluginManager 注册为 PLUGIN_CATEGORY,这里跳过重注,
        # 避免被默认分类 "mcp" 覆盖(否则扩展工具列表会把插件归到 mcp 类)。
        entry = existing.get(t.name)
        if entry is not None and entry.category == PLUGIN_CATEGORY:
            continue
        is_core = t.name in CORE_TOOL_NAMES
        keywords = keywords_map.get(t.name, [])
        category = categories_map.get(t.name, "mcp")
        registry.register(t, keywords, category, is_core=is_core)
