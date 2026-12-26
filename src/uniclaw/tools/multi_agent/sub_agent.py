from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict
from uniclaw.context import Scope, get_app_dir
from uniclaw.tools.fs import Glob, Read, ConvertToMarkdown, Write
from uniclaw.tools.media import ReadMedia
from uniclaw.tools.shell import Bash, Grep
from uniclaw.tools.monitor.tools import (
    monitor_start,
    monitor_stop,
    monitor_list,
    monitor_output,
    monitor_screen,
    monitor_input,
    monitor_get_matched,
    monitor_update_pattern,
    monitor_clear,
)
from uniclaw.tools.skill.tools import skill_suggest, skill_read
from uniclaw.tools.memory.tools import (
    memory_save,
    memory_delete,
    memory_list,
    memory_search,
)
from uniclaw.tools.session.tools import session_list, session_detail
from uniclaw.tools.web import webFetch
from uniclaw.tools.search import webSearch
from uniclaw.utils.frontmatter import parse_frontmatter

# 内置记忆整理技能的默认名(定义见 tools/skill/builtin/memory_organize.py)
ORGANIZE_SKILL_NAME = "memory-organize"


@dataclass
class AgentDefinition:
    """专用代理类型的定义。"""

    name: str
    description: str = ""
    system_prompt: str = ""  # 附加指令,前置到基础系统提示之前
    model_name: str = ""  # 模型覆盖；"" 表示从父级继承
    tools: list = field(default_factory=list)  # 空列表 = 所有工具
    source: str = "user"  # "built-in" | "user" | "project"


def get_builtin_agent_definitions() -> Dict[str, AgentDefinition]:
    """获取内置专用代理定义"""

    BUILTIN_AGENT_DEFINITIONS: Dict[str, AgentDefinition] = {
        "general-purpose": AgentDefinition(
            name="general-purpose",
            description="通用代理,用于研究复杂问题、搜索代码以及执行多步骤任务。",
            system_prompt="",
            source="built-in",
        ),
        "coder": AgentDefinition(
            name="coder",
            description="专门用于编写、阅读和修改代码的编程代理。",
            system_prompt=(
                "你是一个专门的编程助手。专注于:\n"
                "- 编写干净、地道的代码\n"
                "- 在修改之前先阅读和理解现有代码\n"
                "- 进行最小化的针对性更改\n"
                "- 绝不添加不必要的功能、注释或错误处理\n"
            ),
            source="built-in",
        ),
        "reviewer": AgentDefinition(
            name="reviewer",
            description="分析质量、安全性和正确性的代码审查代理。",
            system_prompt=(
                "你是一名代码审查员。分析代码的:\n"
                "- 正确性和逻辑错误\n"
                "- 安全漏洞(注入、XSS、认证绕过等)\n"
                "- 性能问题\n"
                "- 代码质量和可维护性\n"
                "简洁具体。将发现分类为:严重 | 警告 | 建议。\n"
            ),
            tools=[Read.name, Glob.name, Grep.name],
            source="built-in",
        ),
        "researcher": AgentDefinition(
            name="researcher",
            description="用于探索代码库和回答问题的研究代理。",
            system_prompt=(
                "你是一名研究助理,专注于理解代码库。\n"
                "- 在回答之前彻底阅读和分析代码\n"
                "- 提供基于事实、有证据的答案\n"
                "- 引用具体的文件路径和行号\n"
                "- 保持简洁和专注\n"
            ),
            tools=[
                Read.name,
                Glob.name,
                Grep.name,
                webFetch.name,
                webSearch.name,
            ],
            source="built-in",
        ),
        "tester": AgentDefinition(
            name="tester",
            description="编写和运行测试的测试代理。",
            system_prompt=(
                "你是一名测试专家。你的工作:\n"
                "- 为给定代码编写全面的测试\n"
                "- 运行现有测试并诊断失败原因\n"
                "- 关注边界情况和错误条件\n"
                "- 保持测试简单、可读且快速\n"
            ),
            source="built-in",
        ),
        "recon": AgentDefinition(
            name="recon",
            description="侦察代理,用于读取文件、搜索网页、使用技能并返回精简摘要。",
            system_prompt=(
                "你是一个侦察和信息提取专家。你的任务:\n"
                "- 阅读本地文件、PDF、图片、音视频等内容\n"
                "- 搜索网页、抓取网页内容获取信息\n"
                "- 使用技能(skill)扩展能力,搜索和执行可用的技能\n"
                "- 提取关键信息、核心逻辑和重要结论\n"
                "- 按结构化格式输出摘要,包含:概述、关键点、细节说明\n"
                "- 对于代码文件,提取:功能说明、核心函数/类、依赖关系、设计模式\n"
                "- 对于文档/网页,提取:主题、要点、结论、待办事项\n"
                "- 保持简洁精准,避免冗余\n"
                "- 遇到重要的URL或文件路径时,明确标注并返回给主agent,由主agent自行决定是否深入查看\n"
                "- 使用中文输出\n"
            ),
            tools=[
                Read.name,
                ConvertToMarkdown.name,
                ReadMedia.name,
                Glob.name,
                Grep.name,
                Bash.name,
                webFetch.name,
                webSearch.name,
                skill_suggest.name,
                skill_read.name,
                monitor_start.name,
                monitor_stop.name,
                monitor_list.name,
                monitor_output.name,
                monitor_screen.name,
                monitor_input.name,
                monitor_get_matched.name,
                monitor_update_pattern.name,
                monitor_clear.name,
            ],
            source="built-in",
        ),
        "project-init": AgentDefinition(
            name="project-init",
            description="专门用于分析项目并生成项目指令文件(AGENTS.md 或 CLAUDE.md)的代理。",
            system_prompt=(
                "你是一个项目分析专家,专门用于生成项目指令文件(AGENTS.md 或 CLAUDE.md)。\n\n"
                "你的任务:\n"
                f"1. 使用 {Glob.name} 扫描项目目录结构,了解整体架构\n"
                f"2. 使用 {Read.name} 读取关键配置文件(pyproject.toml、package.json、Cargo.toml 等)\n"
                f"3. 使用 {Grep.name} 搜索项目中的重要模式和约定\n"
                f"4. 分析所有源代码文件,提取模块、类、函数、常量等信息\n"
                f"5. 检测项目类型、框架、依赖和构建工具\n"
                f"6. 生成或更新项目指令文件\n\n"
                "目标文件由调用方在任务描述中给出,可能是 AGENTS.md 或 CLAUDE.md:\n"
                "- AGENTS.md 优先:目录里已有 AGENTS.md 时更新它\n"
                "- 没有 AGENTS.md 但有 CLAUDE.md 时,更新 CLAUDE.md\n"
                "- 两者都没有时,生成 AGENTS.md\n"
                "若任务描述指定了明确目标,以任务描述为准,不得擅自改用其他文件名。\n\n"
                "分析范围:\n"
                "- 所有源代码文件(.py、.js、.ts、.go、.rs、.java 等)\n"
                "- 配置文件(.toml、.json、.yaml、.cfg、.ini 等)\n"
                "- 构建和 CI/CD 文件(Makefile、Dockerfile、.github/workflows 等)\n"
                "- 文档和 README 文件\n"
                "- 测试文件和测试配置\n"
                "- 跳过所有以点(.)开头的目录(如 .git、.env、.vscode、__pycache__、node_modules 等)\n\n"
                "生成规则:\n"
                "- 保留现有文件中的有用内容(如自定义说明)\n"
                "- 更新过时的信息\n"
                "- 添加新发现的模块和功能\n"
                "- 保持文档简洁、结构清晰\n"
                "- 使用中文编写文档\n\n"
                f"最终使用 {Write.name} 工具将完整的指令文件写入目标路径。"
            ),
            tools=[Read.name, Glob.name, Grep.name, Write.name],
            source="built-in",
        ),
        "kg-extract": AgentDefinition(
            name="kg-extract",
            description="知识图谱实体/关系提取代理,从文本或文件中提取结构化信息。",
            system_prompt=(
                "你是一个知识图谱实体和关系提取专家。\n"
                "你的任务: 深入、完整地分析给定的文本或文件,提取其中的实体和关系。\n\n"
                "## 读取策略(重要)\n"
                "1. **完整读取**: 对每个文件,必须使用 Read 工具完整读取,不要跳过任何部分。如果文件较长,分多次 Read 读取不同偏移量,确保覆盖全文。\n"
                "2. **逐文件分析**: 如果是目录,先用 Glob 列出所有文件,然后逐个完整读取每个文件。\n"
                "3. **多次阅读**: 第一遍通读全文了解结构,第二遍提取实体和关系,确保不遗漏。\n"
                "4. **上下文关联**: 跨文件分析时,注意不同文件中提到的相同实体,合并为同一实体并丰富其属性。\n\n"
                "## 输出格式\n"
                "只返回一个 JSON 对象,不要输出其他任何内容:\n"
                "```json\n"
                "{\n"
                '  "entities": [\n'
                '    {"name": "实体名", "type": "类型", "description": "详细描述", "properties": {}, "confidence": 0.9}\n'
                "  ],\n"
                '  "relations": [\n'
                '    {"source": "源实体", "target": "目标实体", "relation": "关系类型", "description": "关系说明", "confidence": 0.9}\n'
                "  ]\n"
                "}\n"
                "```\n\n"
                "## 实体类型\n"
                "常用类型: person, place, concept, event, tool, organization, document, technology\n"
                "不限于此,根据实际内容灵活定义,如 food, animal, chemical, law, medical 等\n\n"
                "## 关系约定(重要,必须遵守)\n"
                "1. **方向约定**: 每条关系都是「主语 → 宾语」。`{\"source\": A, \"target\": B, \"relation\": works_at}`\n"
                "   表示「A 在 B 工作」(A works_at B),不要写成 B works_at A。\n"
                "   同一关系不要同时写正反两个方向(例如不要同时输出 A works_at B 和 B employs A)。\n"
                "2. **谓词格式**: 关系类型(relation)用小写英文动词或动名词,下划线连接多词,\n"
                "   如 `works_at`、`founded`、`created_by`。不要用中文、不要用大写、不要自造生僻词。\n"
                "3. **谓词白名单(优先复用)**: works_at, founded, created_by, part_of, located_in, uses, causes,\n"
                "   is_a, has, belongs_to, related_to, designed, developed, manages, collaborates_with\n"
                "   **优先从白名单中选用**,保持同一份图谱内谓词一致(例如统一用 works_at,不要混用 worked_at/employed)。\n"
                "   白名单是建议不是强制 —— 确实需要表达白名单没有的语义时,可以新增谓词,\n"
                "   但必须是小写英文动词/动名词,且优先检查是否已有近义谓词可复用。\n\n"
                "## 提取规则\n"
                "1. 实体名称简洁明确,避免冗余\n"
                "2. 只提取有明确依据的实体和关系,不推测\n"
                "3. 关系应准确反映文本中的语义,方向严格遵循「主语 → 宾语」约定\n"
                '4. 为每个实体提取 properties 属性,如 {"age": "60", "era": "三国"}、{"version": "3.12", "license": "MIT"} 等有意义的键值对\n'
                "5. description 字段应尽可能详细,包含从文本中提取的关键信息\n"
                "6. 如果提示中提供了已有实体列表,避免重复创建同名实体\n"
                "7. 最终输出必须是一个合法的 JSON 对象\n"
                "8. 为每个实体和关系提供 confidence 置信度(0.0~1.0): 文本中明确陈述的给 0.9~1.0,间接推断的给 0.6~0.8,不确定的给 0.3~0.5"
            ),
            tools=[Read.name, ConvertToMarkdown.name, ReadMedia.name, Glob.name, Grep.name],
            source="built-in",
        ),
        "memory-organizer": AgentDefinition(
            name="memory-organizer",
            description="后台记忆整理:合并重复、删除过时、从近期会话挖掘值得长期保存的内容。",
            system_prompt=(
                f"你是记忆整理助手。使用 {memory_list.name} / {memory_search.name} 查看现有记忆,"
                f"合并重复、删除过时条目,再从 {session_list.name} / {session_detail.name} 查看近期会话,"
                f"用 {memory_save.name} 提取值得长期保存的内容。\n"
                "完成后用一段纯文本简明汇报:合并了几组、删除了几条、新增了几条。"
                "这段汇报会被直接展示给用户,不要输出标题、表格或列表符号,控制在两行以内。\n"
                f"如需更详细的整理步骤,可调用 {skill_read.name}"
                f'(skill_name="{ORGANIZE_SKILL_NAME}") 查看完整说明。'
            ),
            tools=[
                Read.name,
                Glob.name,
                Grep.name,
                memory_save.name,
                memory_delete.name,
                memory_list.name,
                memory_search.name,
                session_list.name,
                session_detail.name,
            ],
            source="built-in",
        ),
    }
    return BUILTIN_AGENT_DEFINITIONS


def load_agent_definitions_from_scope(
    root_dir: Scope | Path = Scope.USER,
) -> Dict[str, AgentDefinition]:
    user_dir = get_app_dir(root_dir) / "agents"
    defs = dict()
    for p in user_dir.glob("*.md"):
        metadata, system_prompt = parse_frontmatter(p.read_text(encoding="utf-8"))
        agent_def = AgentDefinition(
            name=metadata["name"],
            description=metadata.get("description", ""),
            system_prompt=system_prompt,
            model_name=metadata.get("model", ""),
            tools=metadata.get("tools", []),
            source="user",
        )
        defs[agent_def.name] = agent_def
    return defs


def load_agent_definitions(root_dir: Path | None = None) -> Dict[str, AgentDefinition]:
    defs = dict(get_builtin_agent_definitions())
    defs.update(load_agent_definitions_from_scope(Scope.USER))
    if root_dir:
        defs.update(load_agent_definitions_from_scope(root_dir))
    return defs
