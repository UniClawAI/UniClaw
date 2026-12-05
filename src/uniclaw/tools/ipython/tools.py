"""
IPython 工具定义 - 提供持久化 Python 交互式执行环境的工具。

支持代码执行、变量管理、历史记录、魔术命令等 IPython 完整功能。
内核中的代码可通过注入的 `tools.call(...)` 直接调用 UniClaw 工具。
"""

import asyncio
import sys
import time

from uniclaw.tools.base import tool, ToolRuntime
from uniclaw.utils.constants import TOOL_ERROR
from .bridge import build_bridge_bootstrap, get_bridge_registry
from .kernel import IPythonKernelManager

# 会话前缀分隔符。内核 ID 形如 "{session_id}:{user_id}"。
_SCOPE_SEP = ":"

# 已做过"控制台编码对齐"的内核 ID。挂在模块级集合而不是 KernelInfo 上:
# 这是纯尽力而为的体验修复,内核重建后重做一次代价极低(一条几行的 cell),
# 不值得为此在 KernelInfo 上加字段;而按内核 ID 记录能避免每次 execute
# 都往内核里塞一条 cell 污染 [In N] 编号。
_console_encoding_done: set[str] = set()

# `!cmd` 输出解码用的自定义 codec 名。挂在 IPython 的 DEFAULT_ENCODING 上,
# 由内核侧按"字节特征"在 UTF-8 与控制台代码页之间选一个。
_CONSOLE_CODEC_NAME = "uniclaw-auto"

# 让内核里 `!cmd` 用自适应编码解码子进程输出。
# 必须在内核侧执行(控制台代码页是内核进程的属性),这里只负责注入。
#
# 为什么不能"先试 UTF-8、失败再回退":
#   GBK 字节有相当比例恰好也是合法 UTF-8。`一一`(GBK = d2 bb d2 bb)按 UTF-8
#   能**无错**解成 `һһ`(U+04BB 西里尔),解码不报错,歧义就藏过去了。
#
# 因此判据是"解出来的像不像乱码",而不是"解码是否报错":
#   GBK 双字节被误当 UTF-8 解码时,结果必然落在 U+0080~U+07FF 的 2 字节区
#   (拉丁扩展/西里尔/亚美尼亚/希伯来等)——因为 UTF-8 的 CJK 是 3 字节
#   (E4~E9 开头),GBK 双字节序列的首字节是 81~FE,拼不出 3 字节 CJK。
#   而真 UTF-8 的中文/日文/韩文是 3 字节字符,根本不会落这个区。
#
#   唯一的干扰是**欧洲重音**(café 的 é = U+00E9),它也在 U+0080~U+07FF。
#   区分靠"成对 vs 孤立":GBK 一个汉字 2 字节 -> 误读后产生**连续 2 个** 2 字节
#   字符;而 café/näive 里的重音是**孤立** 1 个,前后是 ASCII。
#   整串全是 2 字节可疑字符时(如 `褍` -> `у`),同样是误读。
#
# 实测 10 万组常用汉字语料 + 真实命令输出 + 日韩/欧洲重音,误判 0。
_CONSOLE_ENCODING_CODE = """
import sys as _sys
if _sys.platform == "win32":
    def _uniclaw_fix_console_encoding():
        import codecs as _cd
        # 控制台代码页: UTF-8 判为乱码时用它。探测失败退回 cp936(中文 Windows)。
        _fallback = "cp936"
        try:
            import ctypes as _ct
            try:
                _cp = int(_ct.windll.kernel32.GetConsoleOutputCP())
            except Exception:
                _cp = int(_ct.windll.kernel32.GetOEMCP())
            if _cp:
                _cand = "cp" + str(_cp)
                _cd.lookup(_cand)
                _fallback = _cand
        except Exception:
            pass

        _NAME = "uniclaw-auto"

        def _mojibake(text):
            \"\"\"该 UTF-8 解码结果是否是 GBK 字节被误读的产物。

            判据: 出现**成对连续**的 U+0080~U+07FF 字符。GBK 双字节汉字误读后
            必然如此;而真实欧洲文本的重音字符是孤立的。
            \"\"\"
            if not text:
                return False
            _run = 0
            for _ch in text:
                _o = ord(_ch)
                # 行结束符(\\\\t \\\\n \\\\r)不算乱码标志: _decode 用 splitlines
                # 切行(keepends=True),每段都带换行,在这里返回 True 会让
                # 所有带换行的真实 UTF-8 输出被误判成 GBK 乱码。
                if _o == 0xFFFD or (_o < 0x20 and _o not in (0x09, 0x0A, 0x0D)):
                    return True
                if 0x80 <= _o <= 0x7FF:
                    _run += 1
                    if _run >= 2:
                        return True
                else:
                    _run = 0
            # 整串都是 2 字节可疑字符(如 `褍` -> `у`),同样是误读
            return _run >= 1 and all(0x80 <= ord(_c) <= 0x7FF for _c in text)

        def _pick(line):
            try:
                return line.decode("ascii")
            except UnicodeDecodeError:
                pass
            _u = None
            try:
                _u = line.decode("utf-8")
            except UnicodeDecodeError:
                pass
            _g = None
            try:
                _g = line.decode(_fallback)
            except UnicodeDecodeError:
                pass
            # 真 UTF-8(中文/日文/韩文/欧洲)优先采信,前提是不像乱码
            if _u is not None and not _mojibake(_u):
                return _u
            if _g is not None:
                return _g
            if _u is not None:
                return _u
            return line.decode(_fallback, "replace")

        def _decode(data, errors="strict"):
            # 逐行判定: 同一 cell 里 cmd 内建(GBK)与 python 子进程(UTF-8)
            # 的输出可能混排,整块统一解码必然错一半。
            _out = []
            for _ln in bytes(data).splitlines(keepends=True):
                _out.append(_pick(_ln))
            return "".join(_out), len(data)

        class _AutoIncrementalDecoder(_cd.IncrementalDecoder):
            \"\"\"供 `%%cmd` / `%%bash` 等 cell magic 用的逐行自适应增量解码器。

            IPython 的 ScriptMagics 在 script.py 里把解码写死成
            `getincrementaldecoder("utf-8")`,cmd 内建命令输出的是控制台
            代码页字节,于是 `%%cmd` 的横幅/中文全变乱码 —— 这条路径
            与 `!cmd` 完全独立(后者走 _process_win32.DEFAULT_ENCODING),
            所以必须单独打补丁。

            增量解码的约束:
            - 一个多字节字符可能被 chunk 边界切开,必须攒到换行再判编码,
              否则半截汉字会被当成残缺 UTF-8 而误判成 GBK;
            - 但纯 ASCII 尾巴没有编码歧义,应当立刻输出,否则 `%%bash` 里
              `printf 'xxx'`(无换行)会一直卡到进程结束才显示;
            - EOF(空 data)或 final 时必须冲刷剩余。
            \"\"\"

            def __init__(self, errors="strict"):
                super().__init__(errors)
                self._buf = b""

            def decode(self, data, final=False):
                self._buf += data
                _out = []
                _i = self._buf.rfind(b"\\n")
                if _i >= 0:
                    _head, self._buf = self._buf[: _i + 1], self._buf[_i + 1:]
                    if _head:
                        _out.append(_decode_text(_head))
                if self._buf:
                    _tail = self._buf
                    if final or not data or max(_tail) < 0x80:
                        _out.append(_decode_text(_tail))
                        self._buf = b""
                return "".join(_out)

            def reset(self):
                super().reset()
                self._buf = b""

            def getstate(self):
                return self._buf, 0

            def setstate(self, state):
                self._buf = state[0]

        def _decode_text(data):
            _out = []
            for _ln in bytes(data).splitlines(keepends=True):
                _out.append(_pick(_ln))
            return "".join(_out)

        def _encode(text, errors="strict"):
            _s = text if isinstance(text, str) else "".join(text)
            return _s.encode("utf-8"), len(_s)

        def _search(name):
            if name.replace("_", "-").lower() != _NAME:
                return None
            return _cd.CodecInfo(
                name=_NAME,
                encode=_encode,
                decode=_decode,
                _is_text_encoding=True,
            )

        def _patch_script_magics():
            \"\"\"让 `%%cmd` / `%%bash` / `%%script` 也走自适应解码。

            直接替换 IPython 模块里的 `getincrementaldecoder` 名字:
            script.py 是在函数体内按模块全局查找该名字的,所以运行时改模块
            属性即可生效,不需要改 IPython 的安装文件(那会在升级时丢失)。
            \"\"\"
            from IPython.core.magics import script as _script

            # 幂等: 注入是"每个内核一次",但内核重连/重复执行注入时不能
            # 把 _gid 再包一层(_gid 套 _gid 会一层层叠加,虽然功能不错但
            # 每次调用都多一次间接,且无法判定已打过补丁)。
            if getattr(_script, "_uniclaw_gid_patched", False):
                return

            _orig = _script.getincrementaldecoder

            def _gid(_name, *a, **kw):
                # 只接管 IPython 传进来的 utf-8;其它编码按原样处理
                if str(_name).lower().replace("-", "") in ("utf8", "utf8sig"):
                    return lambda **k: _AutoIncrementalDecoder(
                        errors=k.get("errors", "strict")
                    )
                return _orig(_name, *a, **kw)

            _script.getincrementaldecoder = _gid
            _script._uniclaw_gid_patched = True

        try:
            if not getattr(_cd, "_uniclaw_codec_installed", False):
                _cd.register(_search)
                _cd._uniclaw_codec_installed = True
            import IPython.utils._process_win32 as _pw
            _pw.DEFAULT_ENCODING = _NAME
            _patch_script_magics()
        except Exception:
            return None
        return _fallback
    _uniclaw_console_encoding = _uniclaw_fix_console_encoding()
"""


async def _ensure_console_encoding(scoped_id: str) -> None:
    """让内核里的 `!cmd` 自适应解码子进程输出(cmd 内建 vs python 子进程)。

    Windows 上 `!cmd` 的输出可能来自两类子进程,编码**不同**:

    - cmd 内建命令 / powershell → 控制台代码页(cp936)
    - `!python -c ...` → 继承 PYTHONIOENCODING=UTF-8,输出 UTF-8

    而 IPython 用**单一** `DEFAULT_ENCODING` 解码全部输出。设成控制台代码页,
    `!python` 的中文就变乱码(`中文` → `涓�鏂�`);设成 UTF-8,cmd 内建的
    中文又变乱码 —— 单一编码只能对一边。

    现在注册一个自适应 codec(`uniclaw-auto`)逐行判定。判据不是"解码是否
    报错": GBK 字节约 5% 恰好也是合法 UTF-8(`一一` 的 GBK 字节按 UTF-8
    解成 `һһ`),必须先解出来再按"是否成对出现的 2 字节可疑字符"识别乱码。
    详见 `_CONSOLE_ENCODING_CODE` 的注释。

    控制台代码页是**每个内核进程**的属性(chcp 只影响当前控制台),
    所以兜底编码由内核侧探测,不写死 cp936。

    尽力而为: 失败不阻断执行,`!cmd` 只是继续沿用原来的解码行为。
    """
    if sys.platform != "win32":  # noqa: SIM108 - 保持显式早退更易读
        return
    if scoped_id in _console_encoding_done:
        return
    mgr = IPythonKernelManager.get_instance()
    if scoped_id not in mgr.kernels:
        return
    try:
        await mgr.execute(
            _CONSOLE_ENCODING_CODE,
            scoped_id,
            timeout=10,
            record_history=False,
        )
    except RuntimeError:
        # 内核不可用 —— 外部条件,不是 bug;下次 execute 时再试
        return
    _console_encoding_done.add(scoped_id)


async def _ensure_tool_bridge(
    scoped_id: str, tool_runtime: ToolRuntime | None
) -> str:
    """确保内核里已注入 `tools` 工具桥对象。

    首次调用时起 RPC server 并把连接信息注入内核命名空间;之后直接复用。
    返回错误说明(空串表示成功) —— 注入失败不该阻断代码执行,
    调用方把错误提示给模型即可。

    注入状态挂在 `KernelInfo.bridge_injected` 上:内核崩溃后重建是全新的
    KernelInfo,全局集合里的旧条目会让注入被误判为"已完成",新内核里实际
    没有 tools 对象,代码里的 tools.call 会 NameError。

    `tool_runtime` 为 None(测试/脚本直调,无 agent 上下文)时不起 RPC server,
    但 `!cmd` 的控制台编码修复照常做 —— 那是内核本身的属性,与工具桥无关。

    非 None 的 tool_runtime 一定来自 agent 主循环或嵌套执行器,config 必然存在;
    这里不额外校验 config —— 真传了一个 config 为 None 的 ToolRuntime 属于
    调用方 bug,让它就地暴露比掩盖更合理。
    """
    # `!cmd` 的控制台编码修复不依赖工具桥 —— 无论有没有 agent 上下文
    # 都要做(它是内核本身的属性)。放在最前面,覆盖下面所有提前返回。
    await _ensure_console_encoding(scoped_id)

    if tool_runtime is None:
        # 无 agent 上下文(测试/脚本)时不起 RPC server
        return ""

    mgr = IPythonKernelManager.get_instance()
    info = mgr.kernels.get(scoped_id)
    if info is None:
        return ""

    config = tool_runtime.config
    parent_id = tool_runtime.tool_call_id

    async def _executor(name: str, args: dict, seq: int) -> str:
        from uniclaw.agent.nested_tool import execute_nested_tool

        return await execute_nested_tool(name, args, config, parent_id, seq)

    try:
        # 每次都更新 executor 闭包 —— 它捕获了 config 与 parent_id。WebUI 的
        # 会话被 LRU 逐出后重新加载会得到**新的** AppConfig/AgentTask,而
        # scoped_id(会话 id + kernel_id)不变、内核也还在。若不刷新,嵌套调用
        # 会拿旧 task 的 extended_mgr 和 event_queue:LRU 保护错对象、
        # 事件发到已死的队列。
        entry, _created = await get_bridge_registry().ensure(
            scoped_id, _executor, config
        )

        # 注入只在每个**内核实例**上做一次: 新内核命名空间里没有 tools。
        # 判断依据是 info.bridge_injected,不是 ensure() 的 created ——
        # server 可以跨内核复用(端口/token 不变),注入不行。
        if info.bridge_injected:
            return ""
        bootstrap = build_bridge_bootstrap(scoped_id, entry.port, entry.token)
        result = await mgr.execute(
            bootstrap, scoped_id, timeout=10, record_history=False
        )
        if not result.success:
            return f"注入 tools 对象失败: {result.error or '内核无输出'}"
        info.bridge_injected = True
        return ""
    except (OSError, RuntimeError) as e:
        # 端口分配失败 / 内核不可用 —— 外部条件,不是 bug
        return f"{type(e).__name__}: {e}"


async def close_bridges_for_session(session_id: str) -> None:
    """关闭某会话全部内核的工具桥(供会话删除等清理路径调用)。

    内核本身由 `IPythonKernelManager.stop_session_kernels()` 同步停止;
    这里只清 RPC server —— 它是 asyncio 资源,需要 await 才能干净关闭。
    """
    prefix = f"{session_id}{_SCOPE_SEP}"
    mgr = IPythonKernelManager.get_instance()
    for kid in [k for k in mgr.kernels if k.startswith(prefix)]:
        # 内核马上要被 stop_session_kernels 停掉;编码标记按内核 ID 记在
        # 模块集合里,不清会让同名重启的内核跳过 `!cmd` 编码修复。
        _console_encoding_done.discard(kid)
        await get_bridge_registry().close(kid)


def _scope_kernel_id(kernel_id: str, tool_runtime: ToolRuntime | None) -> str:
    """给内核 ID 加上当前会话前缀,避免跨会话共享同一个内核。

    `IPythonKernelManager` 是进程级单例,而每个 WebUI 会话是独立的 AgentTask。
    若不加前缀,两个会话的 `default` 内核就是同一个 —— 变量互相污染,接入工具
    回调后调用更会串到错误的会话。

    tool_runtime 为 None 时(测试或无 agent 上下文)原样返回,保持既有行为。
    """
    if tool_runtime is None:
        return kernel_id
    try:
        session_id = tool_runtime.config.current_agent.session.id
    except (AttributeError, TypeError):
        return kernel_id
    if not session_id:
        return kernel_id
    return f"{session_id}{_SCOPE_SEP}{kernel_id}"


def _strip_scope_in_error(
    message: str, scoped_id: str, display_id: str
) -> str:
    """把错误信息里的带前缀内核 ID 换回用户输入的短 ID。

    内核层抛出的报错(如 "内核 '{scoped}' 不存在")会带上会话前缀,
    LLM 看到后可能照着带前缀的 ID 再次调用,越写越长。
    """
    if scoped_id == display_id:
        return message
    return message.replace(scoped_id, display_id)


@tool
async def ipython_start(
    kernel_id: str = "default",
    kernel_name: str = "python3",
    tool_runtime: ToolRuntime = None,
) -> str:
    """
    启动一个 IPython 内核,用于执行 Python 代码(变量持久化)。

    内核启动后变量会持久保存,后续调用 ipython_execute 时可继续使用。
    支持同时运行多个内核(通过 kernel_id 区分)。
    用完后请调用 ipython_stop 关闭内核以释放资源。
    内核按会话隔离:不同会话的同名 kernel_id 互不影响。

    Args:
        kernel_id: 内核标识符,默认为 "default"。可启动多个内核并用不同 ID 区分。
        kernel_name: Jupyter 内核名称,默认为 "python3"。

    Returns:
        str: 启动结果消息。
    """
    mgr = IPythonKernelManager.get_instance()
    scoped_id = _scope_kernel_id(kernel_id, tool_runtime)
    try:
        await mgr.start_kernel(scoped_id, kernel_name)
        return f"IPython 内核 '{kernel_id}' 已启动 (kernel_name={kernel_name})。变量将在多次执行间持久保存。"
    except RuntimeError as e:
        # 多内核场景下补上 kernel_id/kernel_name,便于定位是哪个内核失败
        return (
            f"{TOOL_ERROR}: 启动内核失败(kernel_id={kernel_id!r}, "
            f"kernel_name={kernel_name!r}): {e}"
        )


@tool
async def ipython_execute(
    code: str,
    kernel_id: str = "default",
    timeout: int = 30,
    tool_runtime: ToolRuntime = None,
) -> str:
    """
    在 IPython 内核中执行 Python 代码。

    支持所有 Python 语法和 IPython 魔术命令(如 %timeit, %matplotlib, %pip 等)。
    变量在多次调用间持久保存。如果内核未启动,会自动启动默认内核。
    内核按会话隔离:不同会话的同名 kernel_id 互不影响。

    代码中可用 `tools` 对象直接调用 UniClaw 工具,适合需要连续多步、且中间结果
    不必进入对话上下文的场景(比逐个调用工具省 token):

        r = tools.call("Bash", command="ls")          # 调任意工具,返回文本
        names = tools.list()                           # 全部工具名(list[str])
        # 工具层错误以 "[TOOL_ERROR]: ..." 文本返回,不抛异常,可据此分支重试
        # 内核里的 !cmd 输出会自动识别 UTF-8 / 控制台代码页(逐行判定)

    `tools` 只在 agent 会话中可用(需要 config 才能做权限与事件分发);
    绕过 agent 直接调本函数时它不存在,代码里请勿依赖。

    不能在这里调用 ipython_* 系列(会与当前内核锁死锁)。

    Args:
        code: 要执行的 Python 代码。支持多行代码、魔术命令(以 % 或 %% 开头)。
        kernel_id: 内核标识符,默认为 "default"。
        timeout: 执行超时秒数,默认 30 秒。

    Returns:
        str: 执行结果,包含输出文本和错误信息(如有)。
    """
    mgr = IPythonKernelManager.get_instance()
    scoped_id = _scope_kernel_id(kernel_id, tool_runtime)

    # 自动启动默认内核 —— 必须用 ensure_kernel(原子 get-or-create)。
    # 原先的"先查 self.kernels 再 start_kernel"在并行首次调用下是 TOCTOU 竞态:
    # 两个调用都看到内核不存在,各起一个,后者覆盖前者 —— 表现为并行两次都拿到
    # [In 1](各自计数从 0 开始),且其中一个内核的 history 永久丢失
    try:
        await mgr.ensure_kernel(scoped_id)
    except RuntimeError as e:
        # 多内核场景下补上 kernel_id,便于定位是哪个内核启动失败
        return f"{TOOL_ERROR}: 自动启动内核失败(kernel_id={kernel_id!r}): {e}"

    # 内部各分支都会顺带做 `!cmd` 的控制台编码修复(每个内核一次)。
    injection_error = await _ensure_tool_bridge(scoped_id, tool_runtime)
    # 无 agent 上下文(纯 Python 脚本/测试直调)时 tools.* 本就不该存在,
    # 不是"注入失败" —— 别在正常结果后追加警告噪音。
    if tool_runtime is None:
        injection_error = ""

    try:
        result = await _execute_with_interrupt(mgr, scoped_id, code, timeout)
        output = result.format()
    except RuntimeError as e:
        # 报错文本里用回用户输入的短 ID,不要把会话前缀露给模型
        return f"{TOOL_ERROR}: {_strip_scope_in_error(str(e), scoped_id, kernel_id)}"
    # 注入失败不阻断代码执行 —— 用户可能只是跑个纯 Python 片段。
    # 但必须提示,否则他写 tools.call(...) 会撞 NameError 却不知为何。
    if injection_error:
        return f"{output}\n\n[警告] 工具桥注入失败,代码中的 tools.* 不可用: {injection_error}"
    return output


async def _execute_with_interrupt(
    mgr: IPythonKernelManager, scoped_id: str, code: str, timeout: int
):
    """执行代码,并在**外层被取消时**中断内核。

    超时本身由 `IPythonKernelManager.execute` 内部处理(补收宽限 → 中断
    → 补收),这里只覆盖另一种停止来源: 调用方(如 WebUI 上点了停止)
    取消了这个协程。

    直接 `await mgr.execute(...)` 时,取消只会放弃等待 —— 内核里的死循环
    仍在满速跑,后续 execute 拿不到 iopub(表现为永久卡住)。

    实现上用 `asyncio.shield` 包住执行任务: 外层被取消时 shield 让执行任务
    继续活着,我们趁机调 interrupt_kernel 发 SIGINT,内核抛 KeyboardInterrupt
    回到 idle,`_collect` 自然返回 —— 这才是真正"停下",而不是"不管它了"。
    """
    exec_task = asyncio.ensure_future(mgr.execute(code, scoped_id, timeout))
    try:
        return await asyncio.shield(exec_task)
    except asyncio.CancelledError:
        await mgr.interrupt_kernel(scoped_id)
        # 等执行任务收尾,避免 _collect 线程悬挂到 GC("Task was destroyed but
        # it is pending")。加超时兜底: 中断信号也可能被内核忽略。
        try:
            await asyncio.wait_for(asyncio.shield(exec_task), timeout=5)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            exec_task.cancel()
        raise


@tool
async def ipython_inspect(
    name: str, kernel_id: str = "default", tool_runtime: ToolRuntime = None
) -> str:
    """
    检查 IPython 内核中变量的详细信息。

    显示变量的类型、值、长度、形状(如有)和文档字符串(如有)。
    适用于检查数据结构、函数签名、类实例等。

    Args:
        name: 要检查的变量名或表达式。
        kernel_id: 内核标识符,默认为 "default"。

    Returns:
        str: 变量的详细信息。
    """
    mgr = IPythonKernelManager.get_instance()
    scoped_id = _scope_kernel_id(kernel_id, tool_runtime)
    try:
        info = await mgr.inspect_variable(name, scoped_id)
        return info.format()
    except RuntimeError as e:
        return f"{TOOL_ERROR}: {_strip_scope_in_error(str(e), scoped_id, kernel_id)}"


@tool
async def ipython_vars(
    kernel_id: str = "default",
    filter_type: str | None = None,
    tool_runtime: ToolRuntime = None,
) -> str:
    """
    列出 IPython 内核中当前所有用户定义的变量。

    显示变量名、类型和值的预览。可用于快速了解当前内核状态。

    Args:
        kernel_id: 内核标识符,默认为 "default"。
        filter_type: 按类型名过滤(可选),如 "int", "str", "DataFrame"。

    Returns:
        str: 变量列表。
    """
    mgr = IPythonKernelManager.get_instance()
    scoped_id = _scope_kernel_id(kernel_id, tool_runtime)
    try:
        vars_list = await mgr.list_variables(scoped_id, filter_type)
    except RuntimeError as e:
        return f"{TOOL_ERROR}: {_strip_scope_in_error(str(e), scoped_id, kernel_id)}"

    if not vars_list:
        return "内核中没有用户定义的变量。"

    lines = [f"内核 '{kernel_id}' 中的变量 ({len(vars_list)} 个):"]
    for v in vars_list:
        lines.append(f"  {v.name}: {v.type_name} = {v.repr_str}")
    return "\n".join(lines)


@tool
async def ipython_history(
    kernel_id: str = "default", last_n: int = 20, tool_runtime: ToolRuntime = None
) -> str:
    """
    获取 IPython 内核的代码执行历史。

    Args:
        kernel_id: 内核标识符,默认为 "default"。
        last_n: 返回最近 N 条记录,默认 20。

    Returns:
        str: 执行历史列表。
    """
    mgr = IPythonKernelManager.get_instance()
    scoped_id = _scope_kernel_id(kernel_id, tool_runtime)
    try:
        history = await mgr.get_history(scoped_id, last_n)
    except RuntimeError as e:
        return f"{TOOL_ERROR}: {_strip_scope_in_error(str(e), scoped_id, kernel_id)}"

    dead = not mgr.is_alive(scoped_id)
    if not history:
        if dead:
            return (
                f"{TOOL_ERROR}: IPython 内核已终止(kernel_id={kernel_id!r}),"
                f"请用 ipython_start 重新启动"
            )
        return f"内核 '{kernel_id}' 暂无执行历史。"

    lines = []
    if dead:
        lines.append(f"注意: 内核 '{kernel_id}' 已终止,以下是终止前的历史。")
    lines.append(f"内核 '{kernel_id}' 最近 {len(history)} 条执行记录:")
    for i, code in enumerate(history, 1):
        preview = code if len(code) <= 200 else code[:200] + "..."
        lines.append(f"  [{i}] {preview}")
    return "\n".join(lines)


@tool
async def ipython_stop(kernel_id: str = "default", tool_runtime: ToolRuntime = None) -> str:
    """
    停止一个运行中的 IPython 内核并释放资源。

    停止后该内核中的所有变量将丢失。

    Args:
        kernel_id: 要停止的内核标识符,默认为 "default"。

    Returns:
        str: 停止结果消息。
    """
    mgr = IPythonKernelManager.get_instance()
    scoped_id = _scope_kernel_id(kernel_id, tool_runtime)
    try:
        msg = await mgr.stop_kernel(scoped_id)
    except RuntimeError as e:
        return f"{TOOL_ERROR}: {_strip_scope_in_error(str(e), scoped_id, kernel_id)}"
    finally:
        # 内核已不存在,工具桥的 RPC server 一并释放。注入标记随
        # KernelInfo 一起消失(内核已被移除),无需单独清理。
        # 控制台编码按内核 ID 记在模块集合里,这里必须一并清掉 ——
        # 否则用同一 ID 重启的新内核会跳过修复,`!cmd` 又变回乱码。
        _console_encoding_done.discard(scoped_id)
        await get_bridge_registry().close(scoped_id)
    return msg


@tool
async def ipython_list_kernels(tool_runtime: ToolRuntime = None) -> str:
    """
    列出当前会话中正在运行的 IPython 内核。

    Returns:
        str: 内核列表,包含 ID、创建时间和执行次数。
    """
    mgr = IPythonKernelManager.get_instance()
    kernels = mgr.list_kernels()

    # 只列本会话的内核,并把前缀还原成用户输入的短 ID
    session_id = None
    if tool_runtime is not None:
        try:
            session_id = tool_runtime.config.current_agent.session.id
        except (AttributeError, TypeError):
            session_id = None
    if session_id:
        prefix = f"{session_id}{_SCOPE_SEP}"
        kernels = [k for k in kernels if k["kernel_id"].startswith(prefix)]
        for k in kernels:
            k["kernel_id"] = k["kernel_id"][len(prefix):]

    if not kernels:
        return "当前没有运行中的 IPython 内核。"

    lines = ["运行中的 IPython 内核:"]
    for k in kernels:
        created = time.strftime("%H:%M:%S", time.localtime(k["created_at"]))
        lines.append(
            f"  - {k['kernel_id']}: 创建于 {created}, "
            f"已执行 {k['execution_count']} 次, "
            f"历史记录 {k['history_length']} 条"
        )
    return "\n".join(lines)


# ============================================================
# 工具注册
# ============================================================


def get_tools(config=None) -> list:
    """获取 IPython 工具列表。"""
    return [
        ipython_start,
        ipython_execute,
        ipython_inspect,
        ipython_vars,
        ipython_history,
        ipython_stop,
        ipython_list_kernels,
    ]


def get_all_tools() -> list:
    """获取所有 IPython 工具。"""
    return get_tools()
