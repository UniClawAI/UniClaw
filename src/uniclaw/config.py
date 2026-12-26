"""配置管理模块 — 从 settings.json 加载持久化配置。

配置文件查找顺序:
1. 项目级:./.UniClaw/settings.json
2. 用户级:~/.UniClaw/settings.json
优先使用项目级配置。
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from uniclaw.provider.types import Protocol
from uniclaw.spinner import BaseSpinner

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from uniclaw.agent import AgentTask
    from uniclaw.tools.session.session import Session, SessionType


class Permissions(StrEnum):
    AUTO = "auto"
    MANUAL = "manual"
    ACCEPT_ALL = "accept-all"
    PLAN = "plan"


class RunMode(StrEnum):
    """运行模式。"""

    CONSOLE = "console"
    WEBUI = "webui"


class DisplayMode(StrEnum):
    """界面类型(由 session_type + run_mode 共同决定)。"""

    CONSOLE = "console"
    WECHAT = "wechat"
    WEBUI = "webui"


@dataclass
class ProviderProfile:
    """单个 LLM 提供商配置。"""

    name: str  # profile 名称(如 "mimo", "deepseek")
    protocol: str  # "openai" 或 "anthropic"
    api_key: str
    base_url: str
    proxy_url: str = ""
    extra_body: dict | None = None  # 请求级自定义 extra_body(JSON 对象),合并进每次调用的 body


@dataclass
class AppConfig:
    """应用配置 dataclass,包含 LLM 配置、运行时状态和 Agent/Session 引用。"""

    # === LLM 配置 (从 settings.json 加载) ===
    model_name: list[str] = field(
        default_factory=list
    )  # 主模型列表(第一个为主,后续为 fallback)
    mini_model_name: list[str] = field(default_factory=list)  # mini 模型列表
    multimodal_model_name: list[str] = field(default_factory=list)  # 多模态模型列表
    large_model_name: list[str] = field(default_factory=list)  # 顾问模型列表
    tts_model: str = ""  # TTS 模型名称
    asr_model: str = ""  # ASR 模型名称
    image_model: str = ""  # 图片生成模型名称
    embedding_model: str = ""  # Embedding 模型名称
    audio: dict | None = None  # TTS 音频配置 (voice, format 等)
    providers: dict[str, ProviderProfile] = field(
        default_factory=dict
    )  # 多 provider 配置
    temperature: float | None = None
    max_tokens: int | None = None
    top_p: float | None = None
    proxy_url: str = ""
    GITHUB_TOKEN: str = ""
    EXA_API_KEY: str = ""
    hf_token: str = ""  # HuggingFace API token
    research_email: str = ""  # 学术 API 联系邮箱 (OpenAlex / SEC EDGAR)
    google_news_hl: str = ""  # Google News 语言 (如 zh-CN)
    google_news_gl: str = ""  # Google News 地区 (如 CN)
    google_news_ceid: str = ""  # Google News ceid (如 CN:zh)
    max_agent_depth: int = 2
    permission_timeout: int = 300
    # 后台记忆整理间隔(天):每个项目(按 root_dir 区分)各自计时,<=0 关闭
    memory_organize_interval_days: int = 5
    trusted_ips: list[str] = field(default_factory=list)  # 可信 IP 列表,跳过登录认证
    permission_mode: str = Permissions.AUTO  # 权限模式(auto/manual/accept-all/plan)

    # === 运行时状态 (不持久化) ===
    verbose: bool = False
    depth: int = 0
    workspace: list[str] = field(default_factory=list)
    writable_dirs: list[str] = field(default_factory=list)
    run_mode: RunMode = RunMode.CONSOLE
    spinner: BaseSpinner = field(default=None, repr=False)  # type: ignore[assignment]
    output_callback: (
        "Callable[[str, str], None] | Callable[[str, str], Awaitable[None]] | None"
    ) = field(default=None, repr=False)
    voice_mode: bool = False  # 语音模式:AI 回复自动 TTS 播放(运行时状态,不持久化)
    computer_use_enabled: bool = False  # Computer Use 模式(运行时状态,不持久化)
    explain_mode: bool | set[str] = (
        False  # 工具解释模式(运行时状态,不持久化): False=关|True=全部|set=指定工具
    )
    unavailable_tool_reasons: dict[str, str] = field(
        default_factory=dict, repr=False
    )  # 不可用扩展工具的原因记录(运行时状态,不持久化),由各模块 get_tools 写入,供 search_tools 提示

    @property
    def is_sub(self) -> bool:
        """是否为子代理(depth > 0)"""
        return self.depth > 0

    def record_unavailable_tools(self, tool_names: list[str], reason: str) -> None:
        """记录不可用的扩展工具及原因(运行时状态)。

        由各模块 get_tools(config) 在判断工具不可用时调用,
        search_tools 搜索到这些工具时会读取并提示原因。

        Args:
            tool_names: 不可用的工具名列表。
            reason: 不可用原因说明(如"未配置 embedding_model")。
        """
        for name in tool_names:
            self.unavailable_tool_reasons[name] = reason

    def clear_unavailable_tools(self, tool_names: list[str]) -> None:
        """清除不可用工具的原因记录(工具恢复可用时调用)。

        由各模块 get_tools(config) 在判断工具可用时调用,与
        record_unavailable_tools 配合,确保原因记录始终反映当前状态
        (工具可用则无原因)。

        Args:
            tool_names: 已恢复可用的工具名列表。
        """
        for name in tool_names:
            self.unavailable_tool_reasons.pop(name, None)

    # === Agent 引用 (必填,session 通过 current_agent.session 访问) ===
    current_agent: AgentTask = field(default=None)  # type: ignore[assignment]
    parent_config: AppConfig | None = field(default=None, repr=False)
    sub_configs: list[AppConfig] = field(default_factory=list, repr=False)

    @property
    def parent_agent(self) -> "AgentTask | None":
        """父代理,通过 parent_config.current_agent 获得。"""
        return self.parent_config.current_agent if self.parent_config else None

    def get_running_subs(self) -> list[AppConfig]:
        """获取正在运行的子代理(RUNNING 状态)。"""
        from uniclaw.agent import AgentStatus

        return [
            sub
            for sub in self.sub_configs
            if sub.current_agent and sub.current_agent.status == AgentStatus.RUNNING
        ]

    def has_running_subs(self) -> bool:
        """是否有正在运行的子代理。"""
        return bool(self.get_running_subs())

    @property
    def root_config(self) -> AppConfig | None:
        """沿 parent_config 链向上追溯,返回最顶级配置(非 sub)。若顶级仍为 sub 则返回 None。"""
        config = self
        while config.parent_config is not None:
            config = config.parent_config
        return config if not config.is_sub else None

    @property
    def root_dir(self) -> Path | None:
        """便捷属性,返回 current_agent.session.root_dir。"""
        return self.current_agent.session.root_dir

    @property
    def is_wechat(self) -> bool:
        """便捷属性,返回 current_agent.session.is_wechat。"""
        return self.current_agent.session.is_wechat

    @property
    def is_free_chat(self) -> bool:
        """便捷属性,返回当前会话是否为自由聊天模式。"""
        from uniclaw.tools.session.session import SessionType

        return self.current_agent.session.session_type == SessionType.FREE_CHAT

    @property
    def display_mode(self) -> DisplayMode:
        """当前界面类型,由 session_type + run_mode 共同决定。"""
        from uniclaw.tools.session.session import SessionType

        session_type = self.current_agent.session.session_type
        if session_type == SessionType.WECHAT:
            return DisplayMode.WECHAT
        if self.run_mode == RunMode.WEBUI:
            return DisplayMode.WEBUI
        return DisplayMode.CONSOLE

    @property
    def is_console(self) -> bool:
        """是否为控制台模式。"""
        return self.display_mode == DisplayMode.CONSOLE

    @property
    def is_webui(self) -> bool:
        """是否为 WebUI 模式。"""
        return self.display_mode == DisplayMode.WEBUI

    def create_sub_config(
        self, name: str, prompt: str, tool_call_id: str = ""
    ) -> AppConfig:
        """创建子代理配置:新 session (同 root_dir),深度+1,复制其他字段。

        Args:
            name: 子代理名称。
            prompt: 子代理的任务提示。
            tool_call_id: 创建该子代理的工具调用 ID(subagent_create 等),
                用于前端把子代理事件精确关联回对应的工具块。默认为空。
        """
        from uniclaw.tools.session.session import Session

        sub_session = Session(root_dir=self.root_dir)
        from uniclaw.agent import AgentTask

        sub_task = AgentTask(
            name=name,
            prompt=prompt,
            session=sub_session,
            tool_call_id=tool_call_id,
        )
        sub_config = AppConfig(
            current_agent=sub_task,
            parent_config=self,
            depth=self.depth + 1,
            model_name=list(self.model_name),
            mini_model_name=list(self.mini_model_name),
            multimodal_model_name=list(self.multimodal_model_name),
            large_model_name=list(self.large_model_name),
            tts_model=self.tts_model,
            asr_model=self.asr_model,
            image_model=self.image_model,
            embedding_model=self.embedding_model,
            audio=self.audio,
            providers=dict(self.providers),
            temperature=self.temperature,
            max_tokens=self.max_tokens,
            top_p=self.top_p,
            proxy_url=self.proxy_url,
            GITHUB_TOKEN=self.GITHUB_TOKEN,
            EXA_API_KEY=self.EXA_API_KEY,
            max_agent_depth=self.max_agent_depth,
            permission_timeout=self.permission_timeout,
            permission_mode=self.permission_mode,
            verbose=self.verbose,
            run_mode=self.run_mode,
            spinner=self.spinner,
            output_callback=self.output_callback,
            workspace=list(self.workspace),
            writable_dirs=list(self.writable_dirs),
        )
        self.sub_configs.append(sub_config)
        return sub_config


def get_config_path() -> Path:
    """获取当前生效的配置文件路径(项目级优先)。
    项目级存在则返回项目级,否则返回用户级。
    """
    from uniclaw.context import get_app_dir, Scope

    project_path = get_app_dir(Path.cwd()) / "settings.json"
    if project_path.exists():
        return project_path
    return get_app_dir(Scope.USER) / "settings.json"


def is_first_launch() -> bool:
    """判断是否首次启动(配置文件不存在、读取失败或缺少 provider 配置)。"""
    path = get_config_path()
    if not path.exists():
        return True
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return True
    has_providers = bool(data.get("providers")) and any(
        p.get("api_key") for p in data.get("providers", {}).values()
    )
    return not has_providers


async def run_setup_wizard() -> AppConfig:
    """首次启动引导程序,提示用户填写必要配置并验证连通性。"""
    from uniclaw.commands.model import fetch_openai_models

    print("\n=== UniClaw 首次启动配置 ===\n")

    data: dict[str, Any] = {}

    # 预设 Base URL
    BASE_URL_MAP: dict[Protocol, list[tuple[str, str]]] = {
        Protocol.OPENAI: [
            ("https://api.openai.com/v1", "OpenAI"),
            ("https://openrouter.ai/api/v1", "OpenRouter"),
            ("https://generativelanguage.googleapis.com/v1beta/openai/", "Google"),
            ("https://api.xiaomimimo.com/v1", "小米 MiMo"),
            ("https://token-plan-cn.xiaomimimo.com/v1", "小米 MiMo 国内"),
        ],
        Protocol.ANTHROPIC: [
            ("https://api.anthropic.com", "官方"),
        ],
    }

    # 第一步:选择 API 兼容协议
    protocols = list(BASE_URL_MAP.keys())
    while True:
        print("选择 API 兼容协议:")
        for i, p in enumerate(protocols, 1):
            print(f"  {i}. {p.upper()} 兼容")
        protocol_idx = input(f"选择 (1-{len(protocols)}, 默认 1): ").strip() or "1"
        if protocol_idx.isdigit() and 1 <= int(protocol_idx) <= len(protocols):
            protocol = protocols[int(protocol_idx) - 1]
            break
        print(f"无效选择,请输入 1-{len(protocols)}。\n")

    # 第二步:选择 Base URL
    urls = BASE_URL_MAP[protocol]
    while True:
        print(f"\n{protocol.upper()} 兼容 API Base URL:")
        for i, (url, name) in enumerate(urls, 1):
            print(f"  {i}. {url:<55} ({name})")
        url_choice = (
            input(f"选择 (1-{len(urls)} 或直接输入 URL, 默认 1): ").strip() or "1"
        )
        if url_choice.isdigit() and 1 <= int(url_choice) <= len(urls):
            base_url = urls[int(url_choice) - 1][0]
            break
        if url_choice.startswith("http"):
            base_url = url_choice
            break
        print("无效输入,请输入序号或完整 URL。\n")

    # 第三步:输入 API Key
    while True:
        api_key = input("API Key: ").strip()
        if api_key:
            break
        print("API Key 不能为空,请重新输入。\n")

    # 第四步:验证连通性并选择模型
    # 根据 base_url 推断 provider 名称
    provider_name = "default"

    # 第四步:验证连通性并选择模型
    protocol_str = protocol.value if hasattr(protocol, "value") else str(protocol)

    if protocol == Protocol.ANTHROPIC:
        from uniclaw.commands.model import fetch_anthropic_models

        models = None
        try:
            models = await fetch_anthropic_models(base_url, api_key)
            print(f"可用模型: {len(models)} 个")
        except Exception as e:
            logger.debug("获取 Anthropic 模型列表失败,跳过: %s", e)

        if not models:
            print("该接口不支持自动获取模型列表,请手动输入模型名称。")
            model = input("模型名称: ").strip()
            if not model:
                print("模型名称不能为空,请重新配置。\n")
                return await run_setup_wizard()
            data["model_name"] = [f"{provider_name}/{model}"]
            data["mini_model_name"] = [f"{provider_name}/{model}"]
            print(f"已选择: {model}")
            data["providers"] = {
                provider_name: {
                    "name": provider_name,
                    "protocol": protocol_str,
                    "api_key": api_key,
                    "base_url": base_url,
                }
            }
            config = _create_config_from_data(data)
            save_config(config)
            print(f"\n配置已保存到: {get_config_path()}\n")
            return config
    else:
        print("正在验证 API 连通性...")
        try:
            models = await fetch_openai_models(base_url, api_key)
            print(f"验证成功,可用模型: {len(models)} 个")
        except Exception as e:
            print(f"验证失败: {e}")
            print("请检查 Base URL 和 API Key 后重试。\n")
            return await run_setup_wizard()

    # 选择模型
    print(f"\n可用模型 ({len(models)} 个):")
    for i, m in enumerate(models, 1):
        print(f"  {i}. {m}")
    while True:
        choice = input(f"\n选择模型 (输入序号或名称, 默认 1): ").strip()
        if not choice:
            choice = "1"
        if choice.isdigit():
            idx = int(choice) - 1
            if 0 <= idx < len(models):
                model = models[idx]
                break
            print(f"序号无效,请输入 1-{len(models)}")
        elif choice in models:
            model = choice
            break
        else:
            print(f"未找到模型 '{choice}',请重新选择")
    data["model_name"] = [f"{provider_name}/{model}"]
    data["mini_model_name"] = [f"{provider_name}/{model}"]
    print(f"已选择: {model}")

    # 生成 providers 配置
    data["providers"] = {
        provider_name: {
            "name": provider_name,
            "protocol": protocol_str,
            "api_key": api_key,
            "base_url": base_url,
        }
    }

    # 保存配置
    config = _create_config_from_data(data)
    save_config(config)
    print(f"\n配置已保存到: {get_config_path()}\n")

    return config


def _normalize_extra_body(extra_body: Any) -> dict | None:
    """归一化 extra_body: 仅接受 JSON 对象 (dict), 其他形态视为未配置。

    手动编辑 settings.json 时可能把 extra_body 填成字符串或数组,
    这里统一收敛为 None, 避免下游合并请求体时抛 TypeError。

    Args:
        extra_body: settings.json 中 provider.extra_body 的原始值。

    Returns:
        非空 dict 原样返回, 空或非法形态返回 None。
    """
    if not isinstance(extra_body, dict) or not extra_body:
        return None
    return extra_body


def _normalize_proxy_url(proxy_url: str) -> str:
    """归一化代理地址: 补上缺失的 http:// 前缀。

    用户常写成 "127.0.0.1:7890" 这种 host:port 形式, 而所有消费方
    (get_proxy / create_http_client / MCP 连接) 都要求以 "http" 开头,
    缺前缀会导致代理配置被静默忽略。
    """
    if not proxy_url:
        return ""
    proxy_url = proxy_url.strip()
    if proxy_url.startswith(("http://", "https://", "socks5://")):
        return proxy_url
    return f"http://{proxy_url}"


def _create_config_from_data(data: dict[str, Any]) -> AppConfig:
    """从原始数据字典创建 AppConfig。"""
    providers = {}
    for name, p in data.get("providers", {}).items():
        providers[name] = ProviderProfile(
            name=p.get("name", name),
            protocol=p.get("protocol", "openai"),
            api_key=p.get("api_key", ""),
            base_url=p.get("base_url", ""),
            proxy_url=_normalize_proxy_url(p.get("proxy_url", "")),
            extra_body=_normalize_extra_body(p.get("extra_body")),
        )
    return AppConfig(
        model_name=data.get("model_name", []),
        mini_model_name=data.get("mini_model_name", []),
        multimodal_model_name=data.get("multimodal_model_name", []),
        large_model_name=data.get("large_model_name", []),
        tts_model=data.get("tts_model", ""),
        asr_model=data.get("asr_model", ""),
        image_model=data.get("image_model", ""),
        embedding_model=data.get("embedding_model", ""),
        audio=data.get("audio"),
        providers=providers,
        temperature=data.get("temperature"),
        max_tokens=data.get("max_tokens"),
        top_p=data.get("top_p"),
        proxy_url=_normalize_proxy_url(data.get("proxy_url", "")),
        GITHUB_TOKEN=data.get("GITHUB_TOKEN", ""),
        EXA_API_KEY=data.get("EXA_API_KEY", ""),
        hf_token=data.get("hf_token", ""),
        research_email=data.get("research_email", ""),
        google_news_hl=data.get("google_news_hl", ""),
        google_news_gl=data.get("google_news_gl", ""),
        google_news_ceid=data.get("google_news_ceid", ""),
        max_agent_depth=data.get("max_agent_depth", 2),
        permission_timeout=data.get("permission_timeout", 300),
        permission_mode=data.get("permission_mode", Permissions.AUTO),
    )


def _normalize_model_field(value: str | list[str] | None) -> list[str]:
    """将模型字段归一化为 list[str]。"""
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value else []
    return [v for v in value if v]


def _resolve_audio_voice(audio: dict | None) -> dict | None:
    """若 audio.voice 是本地音频文件路径,转为 data URI。"""
    if not audio or not isinstance(audio.get("voice"), str):
        return audio
    voice: str = audio["voice"]
    # 已经是 data URI 或 URL,跳过
    if voice.startswith("data:") or "://" in voice:
        return audio
    from uniclaw.utils.audio import voice_file_to_data_uri

    try:
        audio["voice"] = voice_file_to_data_uri(voice)
    except (FileNotFoundError, ValueError):
        pass
    return audio


def _load_settings_json() -> dict[str, Any]:
    """从 settings.json 读取原始数据。"""
    data: dict[str, Any] = {}
    path = get_config_path()
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            pass

    # 默认值
    defaults = {
        "providers": {},
        "temperature": None,
        "max_tokens": None,
        "top_p": None,
        "max_agent_depth": 2,
        "permission_timeout": 300,
        "permission_mode": Permissions.AUTO,
    }
    for k, v in defaults.items():
        if k not in data:
            data[k] = v

    # model_name / mini_model_name / multimodal_model_name 归一化为 list
    data["model_name"] = _normalize_model_field(data.get("model_name"))
    data["mini_model_name"] = _normalize_model_field(data.get("mini_model_name"))
    data["multimodal_model_name"] = _normalize_model_field(
        data.get("multimodal_model_name")
    )
    data["large_model_name"] = _normalize_model_field(data.get("large_model_name"))

    # mini_model_name 默认等于 model_name
    if data["model_name"] and not data["mini_model_name"]:
        data["mini_model_name"] = list(data["model_name"])

    # audio.voice 文件路径转 data URI
    data["audio"] = _resolve_audio_voice(data.get("audio"))

    return data


def load_config(
    root_dir: Path | None = None,
    spinner: BaseSpinner | None = None,
    session: Session | str = "",
    run_mode: RunMode = RunMode.CONSOLE,
    session_type: SessionType | None = None,  # None 则使用 Session 默认值
    system_prompt: str | None = None,
) -> AppConfig:
    """从 settings.json 加载配置,内部创建 Session 和 AgentTask(name="root")。

    Args:
        root_dir: 工作目录(若传入 session 可为 None,从 session.root_dir 取)
        spinner: 旋转器实例(子代理共享同一实例)
        session: 可选,传入已有 Session 则直接复用,否则新建
        run_mode: 运行模式,控制输入输出方式(console/wechat/webui)
        session_type: 会话类型,有值时覆盖 Session 的默认值
        system_prompt: 自定义系统提示词,有值时跳过默认构建逻辑
    """
    # 默认值
    if spinner is None:
        from uniclaw.spinner import NoopSpinner

        spinner = NoopSpinner()

    # 创建 Session 和 AgentTask
    from uniclaw.tools.session.session import Session

    from uniclaw.tools.session.session import SessionType

    if not isinstance(session, Session):
        session = Session(
            root_dir=root_dir,
            id=session,
            session_type=session_type or SessionType.CONSOLE,
            system_prompt=system_prompt,
        )
    elif session_type is not None:
        session.session_type = session_type
    from uniclaw.agent import AgentTask

    task = AgentTask(name="root", prompt="", session=session)

    # root 任务拥有独立的 TodoList(内含 OverseerManager)
    from uniclaw.tools.todolist import TodoList

    task.todolist = TodoList()

    # root 任务拥有独立的 GoalManager
    from uniclaw.tools.todolist.goal import GoalManager

    task.goal_manager = GoalManager()

    # 读取 settings.json
    data = _load_settings_json()

    # 解析 providers
    providers = {}
    for name, p in data.get("providers", {}).items():
        providers[name] = ProviderProfile(
            name=p.get("name", name),
            protocol=p.get("protocol", "openai"),
            api_key=p.get("api_key", ""),
            base_url=p.get("base_url", ""),
            proxy_url=_normalize_proxy_url(p.get("proxy_url", "")),
            extra_body=_normalize_extra_body(p.get("extra_body")),
        )

    return AppConfig(
        current_agent=task,
        spinner=spinner,
        run_mode=run_mode,
        model_name=data.get("model_name", []),
        mini_model_name=data.get("mini_model_name", []),
        multimodal_model_name=data.get("multimodal_model_name", []),
        large_model_name=data.get("large_model_name", []),
        tts_model=data.get("tts_model", ""),
        asr_model=data.get("asr_model", ""),
        image_model=data.get("image_model", ""),
        embedding_model=data.get("embedding_model", ""),
        audio=data.get("audio"),
        providers=providers,
        temperature=data.get("temperature"),
        max_tokens=data.get("max_tokens"),
        top_p=data.get("top_p"),
        proxy_url=_normalize_proxy_url(data.get("proxy_url", "")),
        GITHUB_TOKEN=data.get("GITHUB_TOKEN", ""),
        EXA_API_KEY=data.get("EXA_API_KEY", ""),
        hf_token=data.get("hf_token", ""),
        research_email=data.get("research_email", ""),
        google_news_hl=data.get("google_news_hl", ""),
        google_news_gl=data.get("google_news_gl", ""),
        google_news_ceid=data.get("google_news_ceid", ""),
        max_agent_depth=data.get("max_agent_depth", 2),
        permission_timeout=data.get("permission_timeout", 300),
        permission_mode=data.get("permission_mode", Permissions.AUTO),
    )


def create_sub_agent_config(
    root_dir: Path | None,
    name: str,
    prompt: str,
    model_name: str | None = None,
    run_mode: RunMode = RunMode.CONSOLE,
) -> AppConfig:
    """为无父代理的场景创建子代理配置 (scheduler 等)。深度默认为1。"""
    from uniclaw.spinner import NoopSpinner

    config = load_config(root_dir=root_dir, spinner=NoopSpinner(), run_mode=run_mode)
    config.current_agent.name = name
    config.current_agent.prompt = prompt
    config.depth = 1
    if model_name:
        config.model_name = [model_name]
    return config


def save_config(config: AppConfig) -> None:
    """保存配置到当前生效的 settings.json。
    只持久化 LLM 配置字段,过滤运行时状态。
    """
    cleaned = {
        "model_name": config.model_name,
        "mini_model_name": config.mini_model_name,
        "multimodal_model_name": config.multimodal_model_name,
        "large_model_name": config.large_model_name,
        "tts_model": config.tts_model,
        "asr_model": config.asr_model,
        "image_model": config.image_model,
        "embedding_model": config.embedding_model,
        "audio": config.audio,
        "temperature": config.temperature,
        "max_tokens": config.max_tokens,
        "top_p": config.top_p,
        "proxy_url": config.proxy_url,
        "GITHUB_TOKEN": config.GITHUB_TOKEN,
        "EXA_API_KEY": config.EXA_API_KEY,
        "hf_token": config.hf_token,
        "research_email": config.research_email,
        "google_news_hl": config.google_news_hl,
        "google_news_gl": config.google_news_gl,
        "google_news_ceid": config.google_news_ceid,
        "max_agent_depth": config.max_agent_depth,
        "permission_timeout": config.permission_timeout,
        "permission_mode": config.permission_mode,
    }

    # 序列化 providers
    cleaned["providers"] = {
        name: {
            "name": p.name,
            "protocol": p.protocol,
            "api_key": p.api_key,
            "base_url": p.base_url,
            **({"proxy_url": p.proxy_url} if p.proxy_url else {}),
            **({"extra_body": p.extra_body} if p.extra_body else {}),
        }
        for name, p in config.providers.items()
    }

    path = get_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cleaned, ensure_ascii=False, indent=2), encoding="utf-8")
