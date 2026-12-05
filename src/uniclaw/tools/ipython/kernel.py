"""
IPython 内核管理 - 管理 IPython 内核生命周期和代码执行。

基于 jupyter_client 实现内核的启动、停止、代码执行、变量检查等功能。
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import json
import logging
import os
import re
import sys
import time
from collections.abc import Generator
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from jupyter_client.blocking.client import BlockingKernelClient
    from jupyter_client.manager import KernelManager

logger = logging.getLogger(__name__)

# ANSI 转义序列(颜色/样式),traceback 里的要剥掉才可读
_ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;]*m")

# inspect_variable 的 repr/str 预览上限(字符)。截断在内核侧完成,
# 避免 20 万元素 list 的全量 repr 穿过 IPC 把上下文/内存打爆。
INSPECT_TEXT_LIMIT = 1200

# 执行超时后补收 idle 的宽限时间(秒)。内核可能恰好在超时瞬间跑完,
# 不补收会把它误判成"超时",并丢掉刚产生的输出。
TIMEOUT_GRACE = 1.0

# 中断内核后等待其回到 idle 的时间(秒)。中断信号是异步的,内核还要把
# 当前 cell 的 KeyboardInterrupt 收尾、发完剩余输出才会发出 idle。
TIMEOUT_AFTER_INTERRUPT = 5.0


def _aborted_error() -> str:
    """内核丢弃了本次执行请求的报错文本。

    中断(上次超时触发)后 ipykernel 会进入 aborting 状态,期间到达的
    execute_request 被直接丢弃 —— 只回一个 shell 通道的 aborted 回复和
    iopub 的 idle,**不发 execute_input、代码一行都没跑**。仅凭 idle 判定
    完成会把它误报成"成功但无输出",上层因此以为代码跑过了。

    不写具体秒数: 丢弃是内核立即决定的,与调用方的 timeout 无关,
    写"超时 N 秒内未开始执行"会让人误以为真的等了 N 秒。
    """
    return (
        "内核丢弃了本次执行(未开始执行),代码没有运行,包括赋值在内的"
        "副作用都不会发生。这通常由上一次执行超时触发的中断引起:中断后"
        "内核会短暂拒绝排队的执行请求。重新调用一次即可(通常第二次就正常)。"
    )


def _timeout_error(timeout: int, interrupted: bool) -> str:
    """执行超时的报错文本。

    超时绝不能返回"成功但无输出" —— 上层会当成代码跑过了。必须说明
    代码没跑完、哪些副作用不会发生,以及内核当前究竟处于什么状态。
    """
    head = f"执行超时({timeout}s),代码未跑完,上方输出只是超时前已产生的部分"
    if interrupted:
        tail = "已发出中断并等内核回到空闲;未执行的代码(含赋值等副作用)不会运行。"
    else:
        tail = (
            "中断信号未能让内核回到空闲,它可能仍在执行之前的代码,"
            "后续调用会排队等待;必要时用 ipython_stop 强制结束。"
        )
    return f"{head}。{tail}"


def _kernel_alive(info: "KernelInfo") -> bool:
    """内核进程是否存活。

    无法判定时(无 kernel_manager / is_alive 抛错)按存活处理,
    避免把慢执行误判成死内核。
    """
    km = info.kernel_manager
    if km is None:
        return True
    checker = getattr(km, "is_alive", None)
    if not callable(checker):
        return True
    try:
        return bool(checker())
    except Exception:
        return True


def _dead_kernel_error(kernel_id: str) -> str:
    """死内核的统一报错文案(带重启指引)。"""
    return (
        f"IPython 内核已终止(kernel_id={kernel_id!r}),请用 ipython_start 重新启动"
    )


@contextlib.contextmanager
def _unescaped_subprocess() -> Generator[None]:
    """临时关掉调试器对子进程参数的重写(仅在 debugpy 附加时生效)。

    VS Code 以 "启动调试" 方式跑 UniClaw 时,进程里装了 pydevd 的
    multiprocess 钩子,`subprocess`/`os.exec*` 的启动参数会被改写成
    "先用 pydevd 包一层再启动子进程"。jupyter_client 启内核正是走
    `subprocess.Popen([python, -m, ipykernel_launcher, ...])`,被改写后
    子进程变成 pydevd 等待调试器连接的桩(Windows 上直接卡死,表现为
    "Kernel died before replying to kernel_info";POSIX 上则等待连接超时)。

    内核是独立进程,不需要被调试,这里用 pydevd 官方的线程局部开关跳过改写。
    线程局部意味着必须在使用它的线程里进入 ——start_kernel 的启动动作跑在
    asyncio.to_thread 的工作线程中,故该上下文必须在 _start 内部打开。
    """
    monkey = None
    try:
        from _pydev_bundle import pydev_monkey  # type: ignore[import-not-found]

        # 只有真的处于"改写子进程参数"状态时才需要干预
        if pydev_monkey._get_apply_arg_patching():
            monkey = pydev_monkey
    except (ImportError, AttributeError):
        # ImportError: 未运行在调试器下(常规路径,绝大多数情况)
        # AttributeError: pydevd 版本差异,缺 _get_apply_arg_patching ——
        #   拿不到状态就当没开改写。宁可少做一次干预,也不让内核启动因
        #   调试器版本不同而中断。
        monkey = None

    if monkey is None:
        yield
        return
    with monkey.skip_subprocess_arg_patch():
        yield


def _unwrap_str_repr(text: str) -> str:
    """还原 IPython displayhook 对字符串结果的 repr 转义。

    `%lsmagic` 等魔术命令"返回"字符串而不是 print,IPython 会用 repr
    展示执行结果 —— 换行变成字面 `\\n`。识别为带转义的字符串字面量时
    还原真实内容;不含转义的短 repr(如 `'hi'`)保持原样。
    """
    if not text or text[0] not in "'\"":
        return text
    if (
        "\\n" not in text
        and "\\t" not in text
        and "\\'" not in text
        and '\\"' not in text
    ):
        return text
    try:
        val = ast.literal_eval(text)
    except (ValueError, SyntaxError, MemoryError, RecursionError):
        return text
    return val if isinstance(val, str) else text


class IopubMsgType(StrEnum):
    """Jupyter iopub 通道的消息类型(见 Jupyter messaging spec)。

    只列本模块 `_collect()` 会处理的几种,其余类型静默跳过。
    用 StrEnum 是因为 `msg["header"]["msg_type"]` 拿到的是裸字符串,
    StrEnum 与 str 相等,比较时可直接用成员名,拼写由类型检查兜住。
    """

    EXECUTE_INPUT = "execute_input"
    STREAM = "stream"
    EXECUTE_RESULT = "execute_result"
    DISPLAY_DATA = "display_data"
    ERROR = "error"
    STATUS = "status"

# ============================================================
# 数据结构
# ============================================================


@dataclass
class KernelInfo:
    """内核连接信息。"""

    kernel_id: str
    kernel_manager: KernelManager
    client: BlockingKernelClient
    created_at: float = field(default_factory=time.time)
    execution_count: int = 0
    history: list[str] = field(default_factory=list)
    # 同一内核的代码执行必须串行,否则并发读取 iopub 队列会错乱
    exec_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # 当前正在执行的 msg_id,中断时用于判定"有执行在跑"。
    # 空串表示空闲 —— interrupt_kernel 在空闲时调用会误伤下一次执行。
    active_msg_id: str = ""
    # 工具桥是否已注入本内核。**挂在 KernelInfo 而不是全局集合**:
    # 内核崩溃后重建是一个全新的 KernelInfo,全局集合里的旧条目会让注入被
    # 误判为"已完成",新内核里实际没有 tools 对象。
    bridge_injected: bool = False


# 单次执行返回给上层的 stdout/stderr 文本上限(字符)。
# 不设上限时,一句 `for i in range(200000): print(i)` 会把几十万行原样灌进
# 上下文 —— 既挤爆 token,又让真正的结论被淹没。ipython_inspect 早有截断,
# 执行输出却没有,这里补齐。
MAX_OUTPUT_CHARS = 30_000

# 截断时保留头尾各多少字符。头看开头发生了什么,尾看最后报错/结果,
# 中间的重复部分才是真正可丢的。
_TRUNC_KEEP_HEAD = 20_000
_TRUNC_KEEP_TAIL = 10_000


def _truncate_output(text: str) -> str:
    """超长输出保留头尾、中间标注省略量。

    头尾都留是因为两种信息都很关键: 开头能看出程序跑到哪一步,结尾往往是
    断言失败/报错的现场。只留头会把最需要的尾部信息丢掉。
    """
    if len(text) <= MAX_OUTPUT_CHARS:
        return text
    head = text[:_TRUNC_KEEP_HEAD]
    tail = text[-_TRUNC_KEEP_TAIL:]
    omitted = len(text) - len(head) - len(tail)
    return (
        f"{head}\n"
        f"...[输出过长已截断: 中间省略 {omitted} 字符,"
        f"原文共 {len(text)} 字符; 需要完整内容请改写代码只打印摘要,"
        f"或把结果写入文件后分段读取]...\n"
        f"{tail}"
    )


@dataclass
class ExecutionResult:
    """代码执行结果。"""

    success: bool
    output: str
    error: str | None = None
    rich_outputs: list[dict] = field(default_factory=list)
    execution_count: int = 0

    def format(self) -> str:
        """格式化为可读文本。"""
        parts = []
        parts.append(f"[In {self.execution_count}]")

        if self.output:
            parts.append(_truncate_output(self.output))

        if self.rich_outputs:
            for out in self.rich_outputs:
                mime = out["type"]
                data = out["data"]
                if mime.startswith("image/"):
                    parts.append(f"[{mime} 图像数据, {len(data)} 字符]")
                elif mime == "text/html":
                    parts.append(f"[HTML 输出]")
                elif mime == "text/latex":
                    parts.append(f"[LaTeX: {data}]")
                else:
                    parts.append(f"[{mime}]")

        if self.error:
            parts.append(f"错误:\n{self.error}")

        return "\n".join(parts)


@dataclass
class VariableInfo:
    """变量详细信息。"""

    name: str
    type_name: str
    repr_str: str
    str_val: str
    doc: str | None = None
    length: int | None = None
    shape: str | None = None
    dtype: str | None = None
    summary: str | None = None

    def format(self) -> str:
        """格式化为可读文本。"""
        parts = [f"变量: {self.name}"]
        parts.append(f"类型: {self.type_name}")
        parts.append(f"值: {self.repr_str}")
        if self.summary:
            parts.append(f"摘要: {self.summary}")
        if self.length is not None:
            parts.append(f"长度: {self.length}")
        if self.shape:
            parts.append(f"形状: {self.shape}")
        if self.dtype:
            parts.append(f"数据类型: {self.dtype}")
        if self.doc:
            doc_preview = self.doc[:600]
            if len(self.doc) > 1000:
                doc_preview += "..."
            parts.append(f"文档: {doc_preview}")
        return "\n".join(parts)


@dataclass
class VariableSummary:
    """变量摘要。"""

    name: str
    type_name: str
    repr_str: str


# ============================================================
# 内核管理器
# ============================================================


class IPythonKernelManager:
    """IPython 内核管理器(单例)。"""

    _instance: "IPythonKernelManager | None" = None

    def __init__(self):
        self.kernels: dict[str, KernelInfo] = {}
        # get-or-create 必须串行: 否则并行的首次 execute 会各自启动一个内核,
        # 后者覆盖 self.kernels[kernel_id],前者成为孤儿 —— 表现为并行两次都拿到
        # [In 1](各自计数从 0 开始),且其中一个内核的 history 永久丢失
        self._start_lock = asyncio.Lock()

    @classmethod
    def get_instance(cls) -> "IPythonKernelManager":
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    async def ensure_kernel(
        self, kernel_id: str = "default", kernel_name: str = "python3"
    ) -> KernelInfo:
        """获取内核,不存在则启动 —— 并发调用只会启动一个。

        自动启动场景(ipython_execute 未显式 start 时)必须走这里,
        直接 start_kernel 的"先查再建"在并发下是 TOCTOU 竞态。
        """
        async with self._start_lock:
            info = self.kernels.get(kernel_id)
            if info is not None:
                return info
            return await self.start_kernel(kernel_id, kernel_name)

    async def start_kernel(
        self, kernel_id: str = "default", kernel_name: str = "python3"
    ) -> KernelInfo:
        """启动一个 IPython 内核。

        Args:
            kernel_id: 内核标识符,用于后续操作指定内核。
            kernel_name: Jupyter 内核名称,默认为 python3。

        Returns:
            KernelInfo: 内核连接信息。

        Raises:
            RuntimeError: 启动失败时抛出。
        """
        if kernel_id in self.kernels:
            existing = self.kernels[kernel_id]
            if _kernel_alive(existing):
                raise RuntimeError(
                    f"内核 '{kernel_id}' 已存在,请先停止或使用其他 ID"
                )
            # 死内核占着 ID 会挡住"用 ipython_start 重新启动",清掉后继续启动
            self.kernels.pop(kernel_id, None)
            try:
                existing.client.stop_channels()
            except Exception:
                pass

        from jupyter_client.manager import KernelManager

        def _start():
            km = KernelManager(kernel_name=kernel_name)
            # 内核必须是不被调试器改写的干净子进程 —— 见 _unescaped_subprocess。
            # 该上下文是线程局部的,而本函数就跑在 to_thread 的工作线程里,正确。
            with _unescaped_subprocess():
                km.start_kernel()
            kc = km.client()
            kc.start_channels()
            try:
                kc.wait_for_ready(timeout=60)
            except Exception as e:
                # 诊断:检查内核进程是否真的死了
                alive = False
                ret = None
                try:
                    if km.provisioner and km.provisioner.process is not None:
                        ret = km.provisioner.process.poll()
                        alive = ret is None
                except Exception:
                    pass
                logger.error(
                    "内核 ready 等待失败: %s (alive=%s, returncode=%s, "
                    "has_kernel=%s)",
                    e,
                    alive,
                    ret,
                    km.has_kernel,
                )
                # 写入诊断文件,便于排查
                try:
                    diag_path = os.path.join(
                        os.environ.get("TEMP", "/tmp"), "uniclaw_ipython_diag.txt"
                    )
                    with open(diag_path, "a", encoding="utf-8") as f:
                        f.write(
                            f"[{time.strftime('%H:%M:%S')}] {e} "
                            f"(alive={alive}, returncode={ret}, "
                            f"has_kernel={km.has_kernel}, pid={km.pid if hasattr(km, 'pid') else None})\n"
                        )
                except Exception as diag_e:
                    logger.error("写入诊断文件失败: %s", diag_e)
                # 进程仍存活(如内核响应慢)则重试一次
                if alive:
                    logger.warning("内核进程仍存活,重试 wait_for_ready...")
                    kc.wait_for_ready(timeout=60)
                else:
                    raise
            return km, kc

        try:
            km, kc = await asyncio.to_thread(_start)
        except Exception as e:
            raise RuntimeError(f"启动内核失败: {e}") from e

        info = KernelInfo(
            kernel_id=kernel_id,
            kernel_manager=km,
            client=kc,
        )
        self.kernels[kernel_id] = info
        return info

    def get_kernel(self, kernel_id: str = "default") -> KernelInfo:
        """获取已存在的内核信息。

        Args:
            kernel_id: 内核标识符。

        Returns:
            KernelInfo: 内核信息。

        Raises:
            RuntimeError: 内核不存在时抛出。
        """
        if kernel_id not in self.kernels:
            available = list(self.kernels.keys())
            if available:
                raise RuntimeError(
                    f"内核 '{kernel_id}' 不存在。可用内核: {available}"
                )
            from .tools import ipython_start
            raise RuntimeError(
                f"内核 '{kernel_id}' 不存在。当前无运行中的内核,请先调用 {ipython_start.name}"
            )
        return self.kernels[kernel_id]

    def is_alive(self, kernel_id: str = "default") -> bool:
        """内核是否存活。不存在时返回 False。"""
        info = self.kernels.get(kernel_id)
        if info is None:
            return False
        return _kernel_alive(info)

    async def interrupt_kernel(self, kernel_id: str = "default") -> bool:
        """中断内核中正在执行的代码(等价于用户在 Jupyter 里按停止键)。

        内核里的死循环/长耗时计算必须靠这个才能停下 —— 取消外层的 asyncio
        task 只会放弃等待,内核进程仍在满速跑,后续 execute 拿不到 iopub。

        空闲时不发中断信号: 那会误伤紧接着的下一次执行。

        Returns:
            bool: 是否真的发出了中断(False 表示内核不存在或当前空闲)。
        """
        info = self.kernels.get(kernel_id)
        if info is None or not _kernel_alive(info):
            return False
        if not info.active_msg_id:
            return False

        def _interrupt() -> None:
            # interrupt_kernel 默认发 SIGINT(Windows 上是控制台中断事件),
            # 被内核的信号处理器转成 KeyboardInterrupt,正常回到 idle
            info.kernel_manager.interrupt_kernel()

        try:
            await asyncio.to_thread(_interrupt)
        except OSError as e:
            # 进程已退出等外部原因,不是 bug —— 中断失败不阻断上层流程
            logger.warning("中断内核 %s 失败: %s", kernel_id, e)
            return False
        return True

    async def stop_kernel(self, kernel_id: str = "default") -> str:
        """停止并移除一个内核。

        Args:
            kernel_id: 内核标识符。

        Returns:
            str: 停止结果消息。
        """
        info = self.get_kernel(kernel_id)

        def _stop():
            try:
                info.client.stop_channels()
            except Exception:
                pass
            try:
                info.kernel_manager.shutdown_kernel(now=True)
            except Exception:
                pass

        try:
            await asyncio.to_thread(_stop)
        finally:
            del self.kernels[kernel_id]

        return f"内核 '{kernel_id}' 已停止"

    async def execute(
        self, code: str, kernel_id: str = "default", timeout: int = 30,
        record_history: bool = True,
    ) -> ExecutionResult:
        """在指定内核中执行代码。

        Args:
            code: 要执行的 Python 代码。
            kernel_id: 内核标识符。
            timeout: 执行超时秒数。
            record_history: 是否记录到执行历史。工具自身的探查代码
                (如 list_variables / inspect_variable 的内部脚本)应传 False,
                避免混入 ipython_history 的用户历史。

        Returns:
            ExecutionResult: 执行结果。

        Raises:
            RuntimeError: 内核不存在或已终止时抛出。
        """
        info = self.get_kernel(kernel_id)

        if not _kernel_alive(info):
            raise RuntimeError(_dead_kernel_error(kernel_id))

        # 同一内核串行执行,避免并发读取 iopub 队列导致消息错乱
        async with info.exec_lock:
            # 计数与历史追加放在锁内: 并发时两次 execute 若在锁外各自
            # +=  再回读共享变量,会拿到同一个编号(如都返回 [In 3])
            if record_history:
                info.history.append(code)
            info.execution_count += 1
            # 先记下本次分配值作兜底;内核返回 execute_input 时以它为准
            local_count = info.execution_count
            try:
                msg_id = info.client.execute(code)
            except Exception as e:
                # 通道已关(内核死亡)或提交失败
                if not _kernel_alive(info):
                    raise RuntimeError(_dead_kernel_error(kernel_id)) from e
                # 通道被 stop_kernel 关掉时异常可能是空消息(如
                # Channel closed 的裸 OSError),直接把 str(e) 拼进去会得到
                # "提交执行失败: "(冒号后为空),无从排查。
                detail = str(e) or type(e).__name__
                raise RuntimeError(f"提交执行失败: {detail}") from e
            info.active_msg_id = msg_id

            # 跨两次 collect(超时 → 中断后补收)共用同一组累积容器,
            # 否则补收会覆盖掉超时前已经收到的输出。
            stdout_parts: list[str] = []
            stderr_parts: list[str] = []
            rich_outputs: list[dict] = []
            # 是否真的发出了中断。仅在超时路径上可能置 True。
            interrupted = False

            def _collect(msg_id: str, first_timeout: float):
                """收本次执行产生的 iopub 消息,直到 idle 或等待超时。

                输出累积到外层容器,本函数只报告状态。

                Args:
                    msg_id: 本次执行的 jupyter 消息 ID。
                    first_timeout: 等待下一条消息的秒数。超时后
                        `_execute_with_interrupt` 会中断内核再带宽限调一次。

                Returns:
                    (error_info, kernel_count, completed, started)。completed
                    表示收到本次执行的 idle;started 表示收到 execute_input
                    (内核真的接受并开始执行本条)。两者都要为 True 才算成功 ——
                    aborted 的请求只有 idle 没有 execute_input,绝不能报成功。
                """
                error_info = None
                kernel_count = None
                completed = False
                started = False

                while True:
                    try:
                        msg = info.client.get_iopub_msg(timeout=first_timeout)
                    except Exception:
                        break

                    # 只处理属于本次执行的消息,跳过残留的其他执行消息
                    parent = msg.get("parent_header", {})
                    parent_id = parent.get("msg_id")
                    if parent_id is not None and parent_id != msg_id:
                        continue

                    msg_type = msg["header"]["msg_type"]
                    content = msg["content"]

                    if msg_type == IopubMsgType.EXECUTE_INPUT:
                        # 内核实际分配的 [In N] 编号,并发下比共享计数器可靠
                        started = True
                        kc = content.get("execution_count")
                        if isinstance(kc, int):
                            kernel_count = kc

                    elif msg_type == IopubMsgType.STREAM:
                        text = content.get("text", "")
                        if content.get("name") == "stdout":
                            stdout_parts.append(text)
                        else:
                            stderr_parts.append(text)

                    elif msg_type == IopubMsgType.EXECUTE_RESULT:
                        kc = content.get("execution_count")
                        if isinstance(kc, int):
                            kernel_count = kc
                        data = content.get("data", {})
                        for mime, val in data.items():
                            if mime == "text/plain":
                                # 字符串结果被 displayhook 用 repr 展示,换行变字面 \n
                                stdout_parts.append(_unwrap_str_repr(val))
                            else:
                                rich_outputs.append({"type": mime, "data": val})

                    elif msg_type == IopubMsgType.DISPLAY_DATA:
                        data = content.get("data", {})
                        for mime, val in data.items():
                            if mime == "text/plain":
                                rich_outputs.append(
                                    {"type": mime, "data": _unwrap_str_repr(val)}
                                )
                            else:
                                rich_outputs.append({"type": mime, "data": val})

                    elif msg_type == IopubMsgType.ERROR:
                        ename = content.get("ename", "Error")
                        evalue = content.get("evalue", "")
                        traceback = content.get("traceback", [])
                        clean_tb = [_ANSI_ESCAPE.sub("", line) for line in traceback]
                        error_info = {
                            "ename": ename,
                            "evalue": evalue,
                            "traceback": clean_tb,
                        }

                    elif msg_type == IopubMsgType.STATUS:
                        if content.get("execution_state") == "idle":
                            if parent.get("msg_id") == msg_id:
                                completed = True
                                break

                return (error_info, kernel_count, completed, started)

            try:
                error_info, kernel_count, completed, started = await asyncio.to_thread(
                    _collect, msg_id, timeout
                )

                # 没收到 idle 且进程已死 → 死内核,不必再补收/中断:
                # 死掉的内核不会再有输出,中断也无处可发。放在补收之前判,
                # 既省掉 1s 宽限 + 5s 中断等待,也避免把"已终止"误报成"超时"。
                if not completed and not _kernel_alive(info):
                    raise RuntimeError(_dead_kernel_error(kernel_id))

                if not completed:
                    # 首轮超时。此时直接返回会在两种情况下出错:
                    #   1) 内核恰好在超时瞬间跑完 —— 输出被丢、误报超时;
                    #   2) 内核仍在跑 —— 返回"成功但无输出",模型当成已执行。
                    # 因此先补收一小段宽限,仍未完成才中断内核。
                    try:
                        error_info, kernel_count, completed, started = (
                            await asyncio.to_thread(_collect, msg_id, TIMEOUT_GRACE)
                        )
                    except Exception:
                        completed = False

                if not completed:
                    # 宽限期间进程可能刚挂掉,再确认一次,免得白等中断
                    if not _kernel_alive(info):
                        raise RuntimeError(_dead_kernel_error(kernel_id))
                    # interrupt_kernel 只在 active_msg_id 非空时才发信号,
                    # 所以必须在清空它之前调用。
                    # 注意它的返回值只表示"信号发出去了",不代表内核真的停了 ——
                    # Windows 上是 SetEvent 唤醒 ParentPollerWindows,而
                    # time.sleep 等阻塞系统调用未必能被它打断。是否真停下
                    # 以下面补收能否拿到 idle 为准。
                    await self.interrupt_kernel(kernel_id)
                    # 中断是异步的: 内核要发完剩余输出、收尾
                    # KeyboardInterrupt 才会发出 idle。不补收就会把
                    # "已中断"误判成"仍在跑"。
                    try:
                        error_info, kernel_count, completed, started = (
                            await asyncio.to_thread(
                                _collect, msg_id, TIMEOUT_AFTER_INTERRUPT
                            )
                        )
                    except Exception:
                        completed = False
                    # 只有真的收到 idle 才算被停住;否则如实报告内核仍忙。
                    interrupted = completed
            finally:
                # 无论如何都清空: 否则 interrupt_kernel 会把空闲期误判成"有执行在跑",
                # 误伤下一次 execute。放在 finally 里,collect 抛异常的路径也不会漏。
                info.active_msg_id = ""

        # 优先用内核实际分配的 execution_count(即 [In N] 的 N),
        # 否则用本次在锁内记下的 local_count — 二者都与"本条执行"绑定
        exec_count = kernel_count if isinstance(kernel_count, int) else local_count

        stdout = "".join(stdout_parts).rstrip()
        stderr = "".join(stderr_parts).rstrip()

        if error_info:
            tb = "\n".join(error_info["traceback"])
            # ipykernel 给每个 cell 生成 murmur2 哈希临时文件名(如 3524816064.py),
            # 语法错误的 evalue 会带上它,无语义。替换为可读标识。
            tmp_name_pat = re.compile(r"\b\d+\.py\b")
            evalue = tmp_name_pat.sub("<input>", error_info["evalue"])
            tb = tmp_name_pat.sub("<input>", tb)
            # 我们主动发的中断会让 cell 以 KeyboardInterrupt 收尾。裸的
            # KeyboardInterrupt traceback 会让模型以为是自己代码的问题,
            # 实际原因是超时 —— 换成超时说明,并附上中断前的部分输出。
            if interrupted and error_info["ename"] == "KeyboardInterrupt":
                return ExecutionResult(
                    success=False,
                    output=stdout,
                    error=_timeout_error(timeout, interrupted=True),
                    rich_outputs=rich_outputs,
                    execution_count=exec_count,
                )
            error_text = f"{error_info['ename']}: {evalue}\n{tb}"
            return ExecutionResult(
                success=False,
                output=stdout,
                error=error_text,
                rich_outputs=rich_outputs,
                execution_count=exec_count,
            )

        if not completed:
            # 没收到 idle = 代码没跑完。绝不能报 success —— 否则上层把
            # "内核正忙着,这条根本没执行"当成"已经跑过了"。
            # 被中断的 cell 若已产生 KeyboardInterrupt,error_info 分支已返回,
            # 这里剩下的是"中断也没等到 idle"的情况。
            return ExecutionResult(
                success=False,
                output=stdout,
                error=_timeout_error(timeout, interrupted),
                rich_outputs=rich_outputs,
                execution_count=exec_count,
            )

        if not started:
            # 收到了 idle 却没有 execute_input = 内核根本没接受这条请求
            # (aborting 状态下直接丢弃,只回 idle)。代码一行都没跑,
            # 报 success 会让上层以为执行过了 —— 这正是要修的假成功。
            return ExecutionResult(
                success=False,
                output=stdout,
                error=_aborted_error(),
                rich_outputs=rich_outputs,
                execution_count=exec_count,
            )

        return ExecutionResult(
            success=True,
            output=stdout,
            error=stderr if stderr else None,
            rich_outputs=rich_outputs,
            execution_count=exec_count,
        )

    async def inspect_variable(
        self, name: str, kernel_id: str = "default"
    ) -> VariableInfo:
        """检查变量的类型、值和详细信息。

        Args:
            name: 变量名。
            kernel_id: 内核标识符。

        Returns:
            VariableInfo: 变量信息。大容器的 repr/str 在内核侧截断到
            INSPECT_TEXT_LIMIT 字符,并附带摘要(如 `list, 长度 200000`)。
        """
        # 用 json.dumps 安全嵌入 name 字符串字面量,避免表达式含引号时语法错误
        name_literal = json.dumps(name, ensure_ascii=False)
        limit = INSPECT_TEXT_LIMIT
        code = f"""
import json as _json
_obj = {name}
def _trunc(_s, _limit={limit}):
    if _s is None:
        return None
    if len(_s) <= _limit:
        return _s
    return _s[:_limit] + '…(截断, 共 ' + str(len(_s)) + ' 字符)'
def _summary(_o):
    _t = type(_o).__name__
    try:
        _n = len(_o)
    except Exception:
        return None
    if isinstance(_o, dict):
        return _t + ', ' + str(_n) + ' 项'
    if isinstance(_o, str):
        return _t + ', ' + str(_n) + ' 字符'
    return _t + ', 长度 ' + str(_n)
try:
    _r = _trunc(repr(_obj))
except Exception:
    _r = '<repr 失败>'
try:
    _s = _trunc(str(_obj))
except Exception:
    _s = '<str 失败>'
_info = {{
    "name": {name_literal},
    "type": type(_obj).__name__,
    "summary": _summary(_obj),
    "repr": _r,
    "str": _s,
}}
try:
    _info["doc"] = _obj.__doc__[:500] if _obj.__doc__ else None
except:
    _info["doc"] = None
try:
    _info["len"] = len(_obj)
except:
    _info["len"] = None
try:
    _info["shape"] = str(_obj.shape)
except:
    _info["shape"] = None
try:
    _info["dtype"] = str(_obj.dtype)
except:
    _info["dtype"] = None
print(_json.dumps(_info, ensure_ascii=False, default=str))
"""
        result = await self.execute(code, kernel_id, timeout=10, record_history=False)
        if not result.success:
            error = (result.error or "").strip()
            # 变量未定义: 内核报 NameError,单独抛出明确提示,避免误导为内核问题
            if "NameError" in error:
                raise RuntimeError(f"变量 '{name}' 未定义")
            raise RuntimeError(f"检查变量失败: {error or '内核无输出'}")

        try:
            data = json.loads(result.output)
        except json.JSONDecodeError:
            raise RuntimeError(
                f"解析变量信息失败: {result.output or '内核无输出(内核可能已终止)'}"
            )

        return VariableInfo(
            name=data["name"],
            type_name=data["type"],
            repr_str=data["repr"],
            str_val=data["str"],
            doc=data.get("doc"),
            length=data.get("len"),
            shape=data.get("shape"),
            dtype=data.get("dtype"),
            summary=data.get("summary"),
        )

    async def list_variables(
        self, kernel_id: str = "default", filter_type: str | None = None
    ) -> list[VariableSummary]:
        """列出内核中的所有用户变量。

        过滤掉内建(builtins 模块属性)和 IPython 自动注入的变量
        (_/In/Out/get_ipython/exit/quit/open 等),只列用户真正定义的。

        Args:
            kernel_id: 内核标识符。
            filter_type: 按类型名过滤(可选)。

        Returns:
            list[VariableSummary]: 变量摘要列表。
        """
        code = """
import json as _json
import builtins as _builtins
_ip = get_ipython()
_ns = _ip.user_ns
_hidden = set(_ip.user_ns_hidden.keys())
_builtins_names = set(dir(_builtins))
_vars = []
for _k, _v in list(_ns.items()):
    if _k.startswith('_'):
        continue
    if _k in _hidden:
        continue
    if _k in _builtins_names and _v is getattr(_builtins, _k, None):
        continue
    try:
        _r = repr(_v)
        if len(_r) > 200:
            try:
                _n = len(_v)
                _note = '…(截断, 共 ' + str(_n) + ' 项, repr ' + str(len(_r)) + ' 字符)'
            except Exception:
                _note = '…(截断, 共 ' + str(len(_r)) + ' 字符)'
            _r = _r[:200] + _note
    except:
        _r = '<无法显示>'
    _vars.append({
        "name": _k,
        "type": type(_v).__name__,
        "repr": _r,
    })
print(_json.dumps(_vars, ensure_ascii=False, default=str))
"""
        result = await self.execute(code, kernel_id, timeout=10, record_history=False)
        if not result.success:
            raise RuntimeError(f"列出变量失败: {result.error or '内核无输出'}")

        try:
            vars_list = json.loads(result.output)
        except json.JSONDecodeError:
            raise RuntimeError(
                f"解析变量列表失败: {result.output or '内核无输出(内核可能已终止)'}"
            )

        summaries = [
            VariableSummary(name=v["name"], type_name=v["type"], repr_str=v["repr"])
            for v in vars_list
        ]

        if filter_type:
            summaries = [
                v for v in summaries if v.type_name.lower() == filter_type.lower()
            ]

        return summaries

    async def get_history(
        self, kernel_id: str = "default", last_n: int = 20
    ) -> list[str]:
        """获取执行历史。

        Args:
            kernel_id: 内核标识符。
            last_n: 返回最近 N 条记录。

        Returns:
            list[str]: 历史代码列表。
        """
        info = self.get_kernel(kernel_id)
        return info.history[-last_n:]

    def list_kernels(self) -> list[dict]:
        """列出所有运行中的内核。

        Returns:
            list[dict]: 内核信息列表。
        """
        result = []
        for kid, info in self.kernels.items():
            result.append(
                {
                    "kernel_id": kid,
                    "created_at": info.created_at,
                    "execution_count": info.execution_count,
                    "history_length": len(info.history),
                }
            )
        return result

    async def stop_all(self):
        """停止所有内核(用于清理)。"""
        kernel_ids = list(self.kernels.keys())
        for kid in kernel_ids:
            try:
                await self.stop_kernel(kid)
            except Exception as e:
                logger.warning(f"停止内核 {kid} 失败: {e}")

    def stop_session_kernels(self, session_id: str) -> list[str]:
        """同步停止某会话的全部内核,返回失败项的错误描述。

        供会话删除等**同步**清理路径调用(stop_kernel 是 async,那里调不了)。
        内核 ID 形如 `{session_id}:{user_id}`,按前缀匹配。
        关停走 kernel_manager.shutdown_kernel(now=True),不等待子进程优雅退出。

        失败项不在此处打日志 —— 本模块无 config,拿不到 UI 通道;由调用方
        统一用 console.ui.warn 输出,保持 tools/ 的输出走 ui 而非 logger 的约定。
        内核已从 self.kernels 移除,清理失败也不会留下悬空条目。
        """
        prefix = f"{session_id}:"
        targets = [kid for kid in self.kernels if kid.startswith(prefix)]
        failures: list[str] = []
        for kid in targets:
            info = self.kernels.pop(kid, None)
            if info is None:
                continue
            try:
                info.client.stop_channels()
            except Exception:
                pass
            try:
                info.kernel_manager.shutdown_kernel(now=True)
            except Exception as e:
                failures.append(f"{kid}: {type(e).__name__}: {e}")
        return failures
