"""IPython 内核 → 父进程的工具调用桥。

让内核中执行的 Python 代码可以直接调用 UniClaw 工具:

    result = await tools.call("Bash", command="ls")
    rows = await tools.call("mcp_tavily_tavily_search", query="...")

实现为 localhost TCP + JSON line 协议。选择 TCP 而非 jupyter comm 的理由:
- 父进程侧 `ipython_execute` 正在 `await asyncio.to_thread(_collect)`,
  阻塞的 iopub 读取在子线程,主事件循环空闲,可以同时处理 RPC 请求;
- 不依赖 jupyter 协议版本,调试时用 nc/telnet 就能手工发请求。
"""

from __future__ import annotations

import asyncio
import json
import secrets
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Awaitable, Callable

if TYPE_CHECKING:
    from uniclaw.config import AppConfig

# 单次 RPC 请求的最大字节数(含参数)。超出直接拒绝,避免内核把内存打爆。
MAX_REQUEST_BYTES = 8 * 1024 * 1024

# 嵌套调用深度上限 —— 防止代码里再调 ipython_execute 形成无限递归。
MAX_NESTING_DEPTH = 3

# 等待工具调用完成时,多久检查一次对端是否已断开(秒)。
# 取小值让"内核被中断 → 立刻取消工具"的延迟足够短:工具若有副作用,
# 越早取消越能避免"报错说没执行、实际跑完了"。
_PEER_POLL = 0.1

# 内核侧等待响应时的 socket 超时(秒)。故意取小值: Windows 上阻塞 socket
# 读期间 KeyboardInterrupt 无法投递,必须周期性回到 Python 字节码,中断
# 才能及时生效并 close 掉 socket(那是父进程取消工具的触发信号)。
_POLL_TIMEOUT = 0.2


@dataclass
class BridgeResult:
    """一次工具调用在 RPC 层的返回结构。"""

    ok: bool
    content: str = ""
    error: str = ""
    # 本条响应后服务端会关闭连接。内核侧据此主动丢弃本地 socket,
    # 否则下一次调用会复用一条已被对端关掉的连接,白白失败一次。
    close: bool = False

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "content": self.content,
            "error": self.error,
            "close": self.close,
        }


# 工具执行器签名: (tool_name, args, seq) -> str
# seq 是本次内核执行内自增的调用序号, 用于生成不重复的子调用 ID
ToolExecutor = Callable[[str, dict, int], Awaitable[str]]


@dataclass
class _BridgeServer:
    """一个会话的 RPC server 实例。"""

    server: asyncio.AbstractServer
    port: int
    token: str
    executor: ToolExecutor
    depth: int = 0
    # 本 server 累计的调用序号, 供子调用 ID 去重(同一父调用下多次 tools.call)
    seq: int = 0
    # 当前会话配置, 让异常/告警走 console.ui 而非裸 logger。可为 None。
    config: AppConfig | None = None
    alive: asyncio.Event = field(default_factory=asyncio.Event)


class _BridgeRegistry:
    """按内核 ID 管理 RPC server 的生命周期。

    每个内核(即每个会话的每个 kernel_id)一个 server 实例,内核停止时关闭。
    端口随机分配(port=0),只监听 127.0.0.1,并带一次性 token —— 同机其他
    进程即使猜到端口,没有 token 也调不动。
    """

    def __init__(self) -> None:
        self._servers: dict[str, _BridgeServer] = {}
        self._lock = asyncio.Lock()

    def get(self, kernel_id: str) -> _BridgeServer | None:
        return self._servers.get(kernel_id)

    async def ensure(
        self, kernel_id: str, executor: ToolExecutor, config: AppConfig | None = None
    ) -> tuple[_BridgeServer, bool]:
        """获取或创建内核的 RPC server。

        Args:
            kernel_id: 内核标识。
            executor: 工具执行器。
            config: AppConfig,用于把异常/告警走 UniClaw 自己的输出通道
                (console.ui 的 warn/err)而不是裸 logger。可为 None ——
                无 agent 上下文时(如测试)退化为不输出。

        Returns:
            (server, created): created 为 True 时调用方需要把连接信息注入内核。
        """
        async with self._lock:
            existing = self._servers.get(kernel_id)
            if existing is not None and not existing.server.is_serving():
                # 已停止(如事件循环重启),清掉重建
                self._servers.pop(kernel_id, None)
                existing = None
            if existing is not None:
                # 执行器与 config 可能随会话变化,总是更新到最新
                existing.executor = executor
                existing.config = config
                return existing, False

            token = secrets.token_urlsafe(24)
            # 用可变的单元素容器在闭包里回填 entry: handler 定义在 start_server
            # 之前,而 entry 要等拿到 server(及其端口)后才能构造。handler 只会在
            # 有连接时被调用,那时 holder 必然已填好。
            holder: dict[str, _BridgeServer] = {}

            async def _handle(
                reader: asyncio.StreamReader, writer: asyncio.StreamWriter
            ) -> None:
                try:
                    await self._serve_connection(reader, writer, token, holder)
                except (asyncio.TimeoutError, ConnectionError, OSError):
                    # 连接层面中断(对端关闭/网络错误)是内核停止、请求中断时的
                    # 常态,不产生任何提示 —— 每轮都可能出现,提示只会刷屏。
                    pass
                except ValueError as e:
                    # 单行超过 readline 上限: 用户的参数确实过大。
                    # 必须**先回一条结构化错误**,否则连接会直接被关掉,内核侧
                    # 只拿到 ConnectionResetError(裸 OSError),提示难以理解。
                    from uniclaw.console.ui import warn

                    entry = holder.get("entry")
                    msg = (
                        f"工具桥请求过大被拒绝(上限 "
                        f"{MAX_REQUEST_BYTES // (1024 * 1024)}MB): {e}"
                    )
                    try:
                        await self._reply(
                            writer, BridgeResult(ok=False, error=msg, close=True)
                        )
                    except (ConnectionError, OSError):
                        pass
                    await warn(msg, entry.config if entry else None)
                finally:
                    try:
                        writer.close()
                    except Exception:
                        pass

            # 单个请求的上限由 StreamReader 的 limit 决定(readline 超过即抛
            # ValueError)。给到 MAX_REQUEST_BYTES,让大参数(长文本写入等)也能走通。
            server = await asyncio.start_server(
                _handle, "127.0.0.1", 0, limit=MAX_REQUEST_BYTES
            )
            port = server.sockets[0].getsockname()[1]
            entry = _BridgeServer(
                server=server,
                port=port,
                token=token,
                executor=executor,
                config=config,
            )
            holder["entry"] = entry
            self._servers[kernel_id] = entry
            return entry, True

    async def _serve_connection(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        token: str,
        holder: dict[str, _BridgeServer],
    ) -> None:
        """处理一条连接上的所有请求(内核侧可复用同一连接多次调用)。

        关键: 请求**不能**用 `await self._dispatch_request(...)` 直接跑。
        内核侧的超时中断只会断开 socket,不会通知父进程 —— 直接 await 的话,
        executor 任务继续在后台跑到底,工具的真实副作用(写文件、删文件)
        照样发生,而 ipython_execute 已经报了"副作用不会运行"。必须把
        dispatch 包成独立 task,连接一断就取消它。
        """
        entry = holder["entry"]
        while True:
            try:
                line = await reader.readline()
            except (ConnectionError, OSError):
                return
            if not line:
                return  # 对端关闭
            # 注: 超过 MAX_REQUEST_BYTES 的单行不会走到这里 —— readline 在
            # StreamReader.limit 处直接抛 ValueError,由 _handle 统一处理。

            task = asyncio.ensure_future(self._dispatch_request(entry, line, token))
            await self._watch_until_done_or_closed(reader, writer, task)

    async def _watch_until_done_or_closed(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        task: "asyncio.Task[BridgeResult]",
    ) -> None:
        """等 task 出结果;期间若对端断开(内核被中断/退出)就取消 task。

        内核侧 `_request()` 在 KeyboardInterrupt 时 close() 掉 socket,这里
        的 readline 会立刻返回 EOF —— 那就是取消 executor 的信号。
        """
        try:
            while True:
                done, _pending = await asyncio.wait({task}, timeout=_PEER_POLL)
                if task in done:
                    break
                # 用 readline 探测对端是否已关: 返回 b"" 即 EOF。
                # 正常请求-响应模型下,客户端在等响应,不会发新数据。
                if await self._peer_closed(reader):
                    self._cancel_quietly(task)
                    return
            try:
                resp = task.result()
            except asyncio.CancelledError:
                return
            except Exception as e:  # noqa: BLE001 - 兜底,不能让连接静默失联
                resp = BridgeResult(ok=False, error=f"{type(e).__name__}: {e}")
            try:
                await self._reply(writer, resp)
            except (ConnectionError, OSError):
                # 对端已断,响应无人接收
                pass
        finally:
            self._cancel_quietly(task)

    @staticmethod
    async def _peer_closed(reader: asyncio.StreamReader) -> bool:
        """对端是否已关闭。

        用 at_eof()(公开 API,只看状态不消费数据)而非 readline 探测:
        正常请求-响应模型下客户端在等回复,此刻若真有数据进来那是下一条
        请求,被我们读走就丢了。
        """
        return bool(reader.at_eof())

    @staticmethod
    def _cancel_quietly(task: "asyncio.Task") -> None:
        """取消任务。不等待其收尾 —— 工具内部的进程清理在自己的
        CancelledError 处理里完成,这里 await 会拖慢连接关闭。"""
        if not task.done():
            task.cancel()

    async def _dispatch_request(
        self, entry: _BridgeServer, line: bytes, token: str
    ) -> BridgeResult:
        try:
            req = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as e:
            return BridgeResult(ok=False, error=f"请求不是合法 JSON: {e}")
        if not isinstance(req, dict):
            return BridgeResult(ok=False, error="请求必须是 JSON 对象")

        if req.get("token") != token:
            return BridgeResult(ok=False, error="token 校验失败")

        op = req.get("op", "call")
        if op == "list":
            return BridgeResult(ok=True, content=await self._list_tools(entry))
        if op != "call":
            return BridgeResult(ok=False, error=f"未知 op: {op}")

        name = req.get("name")
        args = req.get("args") or {}
        if not isinstance(name, str) or not name:
            return BridgeResult(ok=False, error="缺少工具名 name")
        if not isinstance(args, dict):
            return BridgeResult(ok=False, error="args 必须是 JSON 对象")

        if entry.depth >= MAX_NESTING_DEPTH:
            return BridgeResult(
                ok=False,
                error=(
                    f"嵌套调用深度超过上限({MAX_NESTING_DEPTH} 层),"
                    f"可能是代码里反复调用 ipython_execute"
                ),
            )

        entry.depth += 1
        entry.seq += 1
        seq = entry.seq
        try:
            content = await entry.executor(name, args, seq)
            return BridgeResult(ok=True, content=content)
        except Exception as e:
            # 工具层面的预期失败已被 execute_nested_tool 转成 [TOOL_ERROR] 文本,
            # 走到这里的只可能是更外层的 bug(如注册表初始化失败)。
            # 转成错误响应返回内核而不是断开连接 —— 断开会让内核侧的等待
            # 永久挂起,比报错更难排查。
            from uniclaw.console.ui import err

            await err(f"嵌套工具调用失败: {name}", entry.config, e)
            return BridgeResult(ok=False, error=f"{type(e).__name__}: {e}")
        finally:
            entry.depth -= 1

    async def _list_tools(self, entry: _BridgeServer) -> str:
        from uniclaw.tools import _ensure_registry
        from uniclaw.tools.registry import ToolRegistry

        # 与 execute_nested_tool 同理: 注册表可能尚未初始化(非 agent 流程)
        await _ensure_registry()
        entries = ToolRegistry.get_instance().get_all_entries()
        names = sorted(entries)
        return "\n".join(names)

    @staticmethod
    async def _reply(writer: asyncio.StreamWriter, result: BridgeResult) -> None:
        payload = json.dumps(result.to_dict(), ensure_ascii=False) + "\n"
        writer.write(payload.encode("utf-8"))
        await writer.drain()

    async def close(self, kernel_id: str) -> None:
        async with self._lock:
            entry = self._servers.pop(kernel_id, None)
            if entry is None:
                return
            entry.server.close()

        # wait_closed 必须放在锁外,且带超时: 内核侧的工具桥客户端在调用成功
        # 后**不会主动断开 socket**(复用连接),Python 3.12+ 的 wait_closed 会等
        # 到所有既有连接结束才返回 —— 直接 await 会永久挂起。锁内等待更糟:
        # 会阻塞其它内核的 ensure/close。server.close() 已停止接受新连接,
        # 旧连接随内核或进程退出自然回收,这里只需短暂等待并放弃。
        try:
            await asyncio.wait_for(entry.server.wait_closed(), timeout=0.5)
        except (asyncio.TimeoutError, RuntimeError, asyncio.CancelledError):
            pass

    async def close_all(self) -> None:
        for kid in list(self._servers):
            await self.close(kid)


_registry = _BridgeRegistry()


def get_bridge_registry() -> _BridgeRegistry:
    return _registry


def build_bridge_bootstrap(kernel_id: str, port: int, token: str) -> str:
    """生成注入内核命名空间的 `tools` 对象定义代码。

    内核侧用法:
        result = tools.call("Bash", command="ls")
        print(result)
        print(tools.list())

    方法做成**同步**:内核执行一个 cell 时本就单线程串行,阻塞等待父进程
    响应不会影响任何并发任务;而且不需要用户理解 await,忘写会拿到 coroutine
    对象这种坑不存在。父进程侧的 RPC 在独立进程,不受内核阻塞影响。

    **线程安全**: 用户可以在 cell 里起线程/线程池并发调 tools.call。请求-响应
    共用一条连接,若不串行化,两个线程会各自 readline 到对方的响应(无报错,
    结果错得无声无息)。故所有请求经 self._lock 串行。

    连接失败或工具返回错误抛 RuntimeError,让内核代码能 try/except。
    """
    safe_kernel_id = json.dumps(kernel_id)
    safe_port = int(port)
    safe_token = json.dumps(token)
    return f'''\
import json as _json, socket as _socket, threading as _threading

class _ToolBridge:
    """父进程工具调用桥(由 UniClaw 注入)。"""

    def __init__(self, port, token, kernel_id):
        self._port = port
        self._token = token
        self._kernel_id = kernel_id
        self._sock = None
        # 自己维护接收缓冲。不能用 sock.makefile("rb") —— 它返回的
        # SocketIO 在**一次超时之后会永久损坏**(CPython 置
        # _timeout_occurred 标志,此后每次读都抛 "cannot read from timed
        # out object"),轮询式读取就无法复用。裸 recv + 手工切行没有这个
        # 限制,且一样不会丢"一次 recv 带回多行"的数据。
        self._buf = b""
        self._lock = _threading.Lock()

    def _connect(self):
        if self._sock is not None:
            return
        self._sock = _socket.create_connection(("127.0.0.1", self._port), timeout=600)
        # 收响应改为"短超时轮询"。Windows 上阻塞的 recv 期间
        # KeyboardInterrupt 无法投递 —— 中断信号会一直挂起到 IO 返回为止
        # (实测 sleep 10s 的读操作要等满 10.0s 才抛)。而父进程正是靠
        # "socket 被关闭"来取消正在跑的工具,内核这边不响应中断就永远不会
        # close,于是 ipython_execute 已报"副作用不会运行",工具却跑完了。
        # 设成短超时后每 200ms 回到 Python 字节码,信号得以立即投递。
        self._sock.settimeout({_POLL_TIMEOUT})

    def _readline_polling(self):
        # 带轮询地读一行(以 \\n 结尾,不含 \\n)。
        while True:
            idx = self._buf.find(b"\\n")
            if idx >= 0:
                line = self._buf[:idx]
                self._buf = self._buf[idx + 1:]
                return line
            try:
                chunk = self._sock.recv(65536)
            except TimeoutError:
                # 这一轮没数据(recv 超时),继续等。Ctrl-C 在这期间被投递。
                # socket.timeout 自 3.10 起就是 TimeoutError,无需再单列。
                continue
            if not chunk:
                # 对端关闭: 缓冲区里可能还有最后一行
                if self._buf:
                    line, self._buf = self._buf, b""
                    return line
                return b""
            self._buf += chunk

    def _request(self, payload):
        with self._lock:
            self._connect()
            try:
                self._sock.sendall(
                    (_json.dumps(payload, ensure_ascii=False) + "\\n").encode("utf-8")
                )
                line = self._readline_polling()
            except KeyboardInterrupt:
                # 用户中断,响应可能还在路上。必须丢弃这条连接 —— 否则
                # 残留响应会被下一次请求读走,导致结果错位。
                # 关闭 socket 同时告诉父进程"取消正在跑的工具调用"。
                self.close()
                raise
            except OSError as e:
                # 连接被重置/关闭(如请求超过服务端上限、父进程重启)。
                # 统一转成 RuntimeError: 与本方法的契约一致(桥接层故障抛
                # RuntimeError),而不是漏出裸 ConnectionResetError 让内核代码
                # 按 OSError 分支处理不了。连接已不可用,必须丢弃。
                self.close()
                raise RuntimeError(
                    "工具桥通信失败(连接已断开,通常是请求过大或父进程重启): "
                    f"{{type(e).__name__}}: {{e}}"
                ) from e
            if not line:
                self.close()
                raise RuntimeError("工具桥连接已关闭,请重试")
            resp = _json.loads(line.decode("utf-8"))
            # 服务端已宣告"回完这条就关连接"(如请求超限)。必须立刻丢弃本地
            # socket —— 否则下一次调用复用这条已被对端关掉的连接,必然失败
            # 一次,用户看到的就是"紧接着的那次调用莫名其妙报错"。
            if resp.get("close"):
                self.close()
            if not resp.get("ok"):
                raise RuntimeError(resp.get("error") or "工具调用失败")
            return resp.get("content", "")

    def call(self, *args, **kwargs):
        """调用一个 UniClaw 工具,返回其文本结果。

        Args:
            工具名(唯一位置参数),如 "Bash" / "mcp_tavily_tavily_search"。
                用 tools.list() 查看全部。
                **故意用 *args 收而不命名为 name**: 很多工具自身就有 name
                参数(memory_save / kg_add_entity / session_note_* / DockerStart)。
                若本方法把首参命名为 name,`tools.call("memory_save", name="x")`
                会直接撞 "got multiple values for argument 'name'" 的 TypeError,
                那些工具就完全无法经桥调用。
            **kwargs: 工具参数,与直接调用时的参数一致。

        Returns:
            str: 工具返回的文本。**工具层面的错误**(工具不存在、参数错误、
                 执行失败)以 "[TOOL_ERROR]: ..." 文本返回,不抛异常 ——
                 与顶层 LLM 看到的一致,代码里可判断 "TOOL_ERROR" 决定是否重试。
                 **仅桥接层面的故障**(连接断开、token 失效、嵌套超深)抛 RuntimeError。
        """
        if not args:
            raise TypeError(
                "tools.call() 缺少工具名: 用法 tools.call('Bash', command='ls')"
            )
        if len(args) > 1:
            raise TypeError(
                "tools.call() 只接受一个位置参数(工具名),工具参数请用关键字传;"
                f"收到 {{len(args)}} 个: {{args[:2]!r}}..."
            )
        tool_name = args[0]
        if not isinstance(tool_name, str) or not tool_name:
            raise TypeError(
                "tools.call() 的工具名必须是非空字符串,"
                f"收到 {{type(tool_name).__name__}}: {{tool_name!r}}"
            )
        return self._request(
            {{"token": self._token, "op": "call", "name": tool_name, "args": kwargs}}
        )

    def list(self):
        """列出所有可调用的工具名。

        Returns:
            list[str]: 工具名列表(已排序)。返回真列表而不是换行分隔的
                字符串 —— 文档里示范的 `for n in tools.list()` 按字符迭代
                是个静默灾难: 只会拿到 'A'、's'、'k' 这样单字符。
        """
        raw = self._request({{"token": self._token, "op": "list"}})
        return [line for line in raw.split("\\n") if line]

    def close(self):
        try:
            if self._sock:
                self._sock.close()
        except Exception:
            pass
        self._sock = None
        # 丢弃未消费的缓冲: 否则断连后残留的响应会被下一次请求读走,
        # 造成结果错位(比"少读一行"更糟)。
        self._buf = b""

tools = _ToolBridge({safe_port}, {safe_token}, {safe_kernel_id})
'''
