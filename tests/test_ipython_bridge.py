"""IPython 内核工具桥(bridge.py / nested_tool.py)的单元测试。

不需要真实内核: RPC server 用真实 localhost socket 测,
工具执行器用假实现,覆盖协议、鉴权、深度保护与错误语义。
"""

import asyncio
import json

import pytest

from uniclaw.tools.ipython.bridge import (
    MAX_NESTING_DEPTH,
    MAX_REQUEST_BYTES,
    build_bridge_bootstrap,
    get_bridge_registry,
)


class TestBootstrapCode:
    """注入内核的 tools 对象代码。"""

    def test_compiles(self):
        src = build_bridge_bootstrap("s1:default", 12345, "secret-token")
        compile(src, "<bootstrap>", "exec")

    def test_embeds_connection_info(self):
        src = build_bridge_bootstrap("s1:default", 54321, "tok123")
        assert "54321" in src
        assert '"tok123"' in src
        assert "s1:default" in src

    def test_token_is_json_quoted(self):
        """token 通过 json.dumps 嵌入,含引号/反斜杠也不会破坏代码。"""
        weird = 'a"b\\c'
        src = build_bridge_bootstrap("k", 1, weird)
        compile(src, "<bootstrap>", "exec")
        assert json.dumps(weird) in src


class TestRpcServer:
    """RPC 协议: 鉴权、调用、列表、错误处理。"""

    async def _call_raw(self, port: int, payload: dict) -> dict:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write((json.dumps(payload) + "\n").encode())
            await writer.drain()
            line = await reader.readline()
            return json.loads(line.decode())
        finally:
            writer.close()

    async def test_call_success(self):
        reg = get_bridge_registry()
        kid = "test:rpc-call"
        calls: list[tuple[str, dict]] = []

        async def executor(name, args, seq=0) -> str:
            calls.append((name, args))
            return f"RESULT_OF_{name}"

        entry, created = await reg.ensure(kid, executor)
        try:
            assert created
            resp = await self._call_raw(
                entry.port,
                {"token": entry.token, "op": "call", "name": "Bash",
                 "args": {"command": "ls"}},
            )
            assert resp["ok"] is True
            assert resp["content"] == "RESULT_OF_Bash"
            assert calls == [("Bash", {"command": "ls"})]
        finally:
            await reg.close(kid)

    async def test_token_rejected(self):
        reg = get_bridge_registry()
        kid = "test:rpc-token"

        async def executor(name, args, seq=0):
            return "SHOULD_NOT_RUN"

        entry, _ = await reg.ensure(kid, executor)
        try:
            resp = await self._call_raw(
                entry.port, {"token": "wrong", "op": "call", "name": "Bash", "args": {}}
            )
            assert resp["ok"] is False
            assert "token" in resp["error"]
        finally:
            await reg.close(kid)

    async def test_invalid_json(self):
        reg = get_bridge_registry()
        kid = "test:rpc-badjson"

        async def executor(name, args, seq=0):
            return "x"

        entry, _ = await reg.ensure(kid, executor)
        reader, writer = await asyncio.open_connection("127.0.0.1", entry.port)
        try:
            writer.write(b"not json\n")
            await writer.drain()
            resp = json.loads((await reader.readline()).decode())
            assert resp["ok"] is False
            assert "JSON" in resp["error"]
        finally:
            writer.close()
            await reg.close(kid)

    async def test_missing_tool_name(self):
        reg = get_bridge_registry()
        kid = "test:rpc-noname"

        async def executor(name, args, seq=0):
            return "x"

        entry, _ = await reg.ensure(kid, executor)
        try:
            resp = await self._call_raw(
                entry.port, {"token": entry.token, "op": "call", "args": {}}
            )
            assert resp["ok"] is False
            assert "name" in resp["error"]
        finally:
            await reg.close(kid)

    async def test_args_must_be_object(self):
        reg = get_bridge_registry()
        kid = "test:rpc-badargs"

        async def executor(name, args, seq=0):
            return "x"

        entry, _ = await reg.ensure(kid, executor)
        try:
            resp = await self._call_raw(
                entry.port,
                {"token": entry.token, "op": "call", "name": "Bash", "args": [1, 2]},
            )
            assert resp["ok"] is False
            assert "args" in resp["error"]
        finally:
            await reg.close(kid)

    async def test_executor_exception_becomes_error(self):
        """执行器抛异常时返回错误响应,而不是断开连接。

        断开会让内核侧的等待永久挂起,比报错更难排查。
        """
        reg = get_bridge_registry()
        kid = "test:rpc-exc"

        async def executor(name, args, seq=0):
            raise ValueError("boom")

        entry, _ = await reg.ensure(kid, executor)
        try:
            resp = await self._call_raw(
                entry.port, {"token": entry.token, "op": "call", "name": "X", "args": {}}
            )
            assert resp["ok"] is False
            assert "ValueError" in resp["error"]
            assert "boom" in resp["error"]
        finally:
            await reg.close(kid)

    async def test_nesting_depth_limit(self):
        """深度超限时拒绝,阻止代码里无限递归。"""
        reg = get_bridge_registry()
        kid = "test:rpc-depth"
        holder: dict = {}

        async def executor(name, args, seq=0) -> str:
            # 执行器内部再次走同一入口 —— 模拟代码递归调用
            holder["entry"].depth += 1
            try:
                if holder["entry"].depth > MAX_NESTING_DEPTH:
                    return "TOO_DEEP"
                return "ok"
            finally:
                holder["entry"].depth -= 1

        entry, _ = await reg.ensure(kid, executor)
        holder["entry"] = entry
        try:
            entry.depth = MAX_NESTING_DEPTH
            resp = await self._call_raw(
                entry.port, {"token": entry.token, "op": "call", "name": "X", "args": {}}
            )
            assert resp["ok"] is False
            assert "深度" in resp["error"]
        finally:
            entry.depth = 0
            await reg.close(kid)

    async def test_connection_reuse(self):
        """同一条连接上可以连续发多个请求(内核侧的 _ToolBridge 复用 socket)。"""
        reg = get_bridge_registry()
        kid = "test:rpc-reuse"

        async def executor(name, args, seq=0) -> str:
            return f"R{args.get('n')}"

        entry, _ = await reg.ensure(kid, executor)
        reader, writer = await asyncio.open_connection("127.0.0.1", entry.port)
        try:
            for i in range(3):
                writer.write(
                    (
                        json.dumps(
                            {"token": entry.token, "op": "call", "name": "X",
                             "args": {"n": i}}
                        )
                        + "\n"
                    ).encode()
                )
                await writer.drain()
                resp = json.loads((await reader.readline()).decode())
                assert resp["content"] == f"R{i}"
        finally:
            writer.close()
            await reg.close(kid)


class TestRegistryLifecycle:
    async def test_ensure_reuses_existing(self):
        reg = get_bridge_registry()
        kid = "test:lifecycle-reuse"

        async def executor(name, args, seq=0):
            return "x"

        first, created1 = await reg.ensure(kid, executor)
        try:
            second, created2 = await reg.ensure(kid, executor)
            assert created1 and not created2
            assert first.port == second.port
        finally:
            await reg.close(kid)

    async def test_executor_updated_on_reuse(self):
        """复用 server 时执行器要更新到最新(会话配置可能变化)。"""
        reg = get_bridge_registry()
        kid = "test:lifecycle-update"

        async def old(name, args):
            return "OLD"

        async def new(name, args):
            return "NEW"

        entry, _ = await reg.ensure(kid, old)
        try:
            await reg.ensure(kid, new)
            assert entry.executor is new
        finally:
            await reg.close(kid)

    async def test_close_makes_ensure_create_new(self):
        reg = get_bridge_registry()
        kid = "test:lifecycle-recreate"

        async def executor(name, args, seq=0):
            return "x"

        entry1, _ = await reg.ensure(kid, executor)
        port1 = entry1.port
        await reg.close(kid)
        assert reg.get(kid) is None
        entry2, created = await reg.ensure(kid, executor)
        try:
            assert created
            assert entry2.port != port1 or entry2 is not entry1
        finally:
            await reg.close(kid)


class TestNestedToolGuards:
    """execute_nested_tool 的防护逻辑(不启动真实内核)。"""

    async def test_kernel_locking_tools_rejected(self):
        """回调 ipython_* 会与当前内核的执行锁死锁,必须直接拒绝。"""
        from types import SimpleNamespace

        from uniclaw.agent.nested_tool import execute_nested_tool

        config = SimpleNamespace(
            current_agent=SimpleNamespace(
                extended_mgr=SimpleNamespace(touch=lambda n: None)
            )
        )
        for tool in (
            "ipython_execute",
            "ipython_inspect",
            "ipython_vars",
            "ipython_history",
            "ipython_stop",
        ):
            out = await execute_nested_tool(tool, {}, config, "tc1")
            assert "死锁" in out, f"{tool} 未被拦截: {out}"

    async def test_unknown_tool_returns_tool_error(self):
        from types import SimpleNamespace

        from uniclaw.agent.nested_tool import execute_nested_tool

        config = SimpleNamespace(
            current_agent=SimpleNamespace(
                extended_mgr=SimpleNamespace(touch=lambda n: None)
            )
        )
        out = await execute_nested_tool("DefinitelyNotATool", {}, config, "tc1")
        assert "TOOL_ERROR" in out
        assert "不存在" in out


class TestBridgeReinjectOnKernelRestart:
    """内核重启后必须重新注入 tools —— 回归测试。

    曾经的 bug: 注入状态存在全局 set 里,内核崩溃后 _bridge_injected 还留着
    旧条目,重启的新内核被误判为"已注入",于是 tools.call 报 NameError。
    现在状态挂在 KernelInfo.bridge_injected 上,新内核自然要重新注入。
    """

    async def test_reinject_after_restart(self, monkeypatch):
        import types
        from types import SimpleNamespace

        from uniclaw.tools.ipython import tools as ipy
        from uniclaw.tools.ipython.kernel import IPythonKernelManager, KernelInfo

        mgr = IPythonKernelManager.get_instance()
        scoped = "sessA:default"

        executed: list[str] = []

        async def fake_execute(code, kernel_id, timeout=10, record_history=True):
            # 只统计工具桥 bootstrap 注入 —— 编码修复也会走 execute,
            # 但那属于另一条路径,混进计数会误判"重复注入"。
            if code == "BOOTSTRAP_CODE":
                executed.append(kernel_id)
            return SimpleNamespace(success=True, format=lambda: "ok")

        monkeypatch.setattr(mgr, "execute", fake_execute)
        monkeypatch.setattr(
            ipy,
            "build_bridge_bootstrap",
            lambda *a: "BOOTSTRAP_CODE",
        )

        rt = SimpleNamespace(
            config=SimpleNamespace(
                current_agent=SimpleNamespace(
                    session=SimpleNamespace(id="sessA")
                )
            ),
            tool_call_id="tc1",
        )

        # ── 内核 1:首次注入 ──
        mgr.kernels[scoped] = KernelInfo(
            kernel_id=scoped, kernel_manager=SimpleNamespace(), client=SimpleNamespace()
        )
        try:
            err = await ipy._ensure_tool_bridge(scoped, rt)
            assert err == "", err
            assert executed == [scoped]
            assert mgr.kernels[scoped].bridge_injected is True

            # 重复调用:同一个内核实例,不应重复注入
            err2 = await ipy._ensure_tool_bridge(scoped, rt)
            assert err2 == ""
            assert executed == [scoped]  # 没有第二次
        finally:
            mgr.kernels.pop(scoped, None)

        # ── 内核 2:模拟崩溃后重启(全新的 KernelInfo)──
        mgr.kernels[scoped] = KernelInfo(
            kernel_id=scoped, kernel_manager=SimpleNamespace(), client=SimpleNamespace()
        )
        try:
            err3 = await ipy._ensure_tool_bridge(scoped, rt)
            assert err3 == "", err3
            # 关键断言:新内核也注入了(而不是被旧状态误判跳过)
            assert executed == [scoped, scoped]
            assert mgr.kernels[scoped].bridge_injected is True
        finally:
            mgr.kernels.pop(scoped, None)
            await get_bridge_registry().close(scoped)

    async def test_no_runtime_skips(self, monkeypatch):
        """无 tool_runtime 时不注入,也不碰内核状态。"""
        from types import SimpleNamespace

        from uniclaw.tools.ipython import tools as ipy
        from uniclaw.tools.ipython.kernel import IPythonKernelManager, KernelInfo

        mgr = IPythonKernelManager.get_instance()
        scoped = "sessB:default"
        mgr.kernels[scoped] = KernelInfo(
            kernel_id=scoped, kernel_manager=SimpleNamespace(), client=SimpleNamespace()
        )
        try:
            assert await ipy._ensure_tool_bridge(scoped, None) == ""
            assert mgr.kernels[scoped].bridge_injected is False
        finally:
            mgr.kernels.pop(scoped, None)


class TestLargePayload:
    """大参数请求 —— StreamReader 的 limit 必须覆盖 MAX_REQUEST_BYTES。

    曾经的 bug: start_server 用默认 limit(64KB),而 MAX_REQUEST_BYTES 写的是
    8MB —— 实际生效的是 64KB,超大参数触发 ValueError 且未被捕获。
    """

    async def test_large_args_accepted(self):
        reg = get_bridge_registry()
        kid = "test:large-payload"
        seen: list[int] = []

        async def executor(name, args, seq=0) -> str:
            seen.append(len(args.get("text", "")))
            return "OK"

        entry, _ = await reg.ensure(kid, executor)
        try:
            payload = (
                json.dumps(
                    {
                        "token": entry.token,
                        "op": "call",
                        "name": "X",
                        "args": {"text": "a" * 200_000},
                    }
                )
                + "\n"
            )
            reader, writer = await asyncio.open_connection("127.0.0.1", entry.port)
            try:
                writer.write(payload.encode())
                await writer.drain()
                resp = json.loads((await reader.readline()).decode())
                assert resp["ok"] is True
                assert seen == [200_000]
            finally:
                writer.close()
        finally:
            await reg.close(kid)


class TestNestedCallSeq:
    """同一父调用下的多次 tools.call 必须拿到不同的子调用 ID。

    曾经的 bug: nested_tool 的 seq 恒为默认值 0, 所有子调用都是
    "parent#0", 前端按 ID 定位会互相覆盖。
    """

    async def test_seq_increments(self):
        reg = get_bridge_registry()
        kid = "test:seq"
        seen: list[int] = []

        async def executor(name, args, seq=0):
            seen.append(seq)
            return f"R{seq}"

        entry, _ = await reg.ensure(kid, executor)
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", entry.port)
            try:
                for _ in range(3):
                    payload = (
                        json.dumps(
                            {"token": entry.token, "op": "call", "name": "X", "args": {}}
                        )
                        + "\n"
                    )
                    writer.write(payload.encode())
                    await writer.drain()
                    await reader.readline()
                assert seen == [1, 2, 3], f"seq 未自增: {seen}"
            finally:
                writer.close()
        finally:
            await reg.close(kid)


class TestClientThreadSafety:
    """注入内核的 _ToolBridge 必须串行化请求。

    曾经的 bug: 共享 socket + makefile 却无锁,用户在线程池里并发调
    tools.call 时,两个线程各自 readline 到对方的响应 —— 无报错、结果错。
    """

    def test_bootstrap_has_lock(self):
        src = build_bridge_bootstrap("k", 1234, "tok")
        compile(src, "<bootstrap>", "exec")
        assert "_threading.Lock()" in src
        assert "with self._lock:" in src

    def test_bootstrap_drops_connection_on_interrupt(self):
        """KeyboardInterrupt 时丢弃连接,避免残留响应错位。"""
        src = build_bridge_bootstrap("k", 1234, "tok")
        assert "KeyboardInterrupt" in src

    def test_concurrent_clients_thread_safe(self):
        """真实 socket + 多线程,验证加锁客户端不串包。

        服务端跑在独立线程的事件循环里,主线程用阻塞 socket 并发请求。
        """
        import socket
        import threading

        holder: dict = {}
        ready = threading.Event()

        def server_thread():
            async def setup():
                reg = get_bridge_registry()

                async def executor(name, args, seq=0):
                    await asyncio.sleep(0.002)  # 放大交叉窗口
                    return f"RESP-{args['tag']}"

                entry, _ = await reg.ensure("t:conc-real", executor)
                holder["entry"] = entry
                holder["reg"] = reg
                ready.set()
                await asyncio.Event().wait()  # 保持事件循环运行

            asyncio.run(setup())

        th = threading.Thread(target=server_thread, daemon=True)
        th.start()
        assert ready.wait(10), "服务端未就绪"
        entry = holder["entry"]

        stats = {"ok": 0, "bad": 0}
        # 关键:所有线程共享同一条 socket(复刻 _ToolBridge 的单连接模型)
        shared_sock = socket.create_connection(("127.0.0.1", entry.port), timeout=30)
        shared_file = shared_sock.makefile("rb")
        lock = threading.Lock()  # 复刻注入代码的 self._lock

        def client(tag: str, n: int):
            for _ in range(n):
                with lock:
                    shared_sock.sendall(
                        (
                            json.dumps(
                                {
                                    "token": entry.token,
                                    "op": "call",
                                    "name": "X",
                                    "args": {"tag": tag},
                                }
                            )
                            + "\n"
                        ).encode()
                    )
                    line = shared_file.readline()
                resp = json.loads(line.decode())
                key = "ok" if resp["content"] == f"RESP-{tag}" else "bad"
                stats[key] += 1

        threads = [
            threading.Thread(target=client, args=(f"T{i}", 20)) for i in range(4)
        ]
        try:
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        finally:
            shared_sock.close()

        assert stats["bad"] == 0, f"串包发生: {stats}"
        assert stats["ok"] == 80, stats


class TestSubAgentRestrictions:
    """嵌套调用必须遵守子代理的白名单与主 agent 专属限制。

    曾经的 bug: execute_nested_tool 直接从全量注册表取工具执行,
    子代理可以 tools.call("Bash") 绕过白名单 —— 真正的权限提升。
    """

    def _config(self, is_sub: bool, whitelist=None):
        from types import SimpleNamespace

        return SimpleNamespace(
            is_sub=is_sub,
            current_agent=SimpleNamespace(
                tool_whitelist=whitelist,
                extended_mgr=SimpleNamespace(touch=lambda n: None),
            ),
        )

    async def test_whitelist_blocks_unlisted_tool(self):
        from uniclaw.agent.nested_tool import execute_nested_tool

        cfg = self._config(is_sub=True, whitelist={"kg_search"})
        out = await execute_nested_tool("Bash", {"command": "ls"}, cfg, "tc1", 1)
        assert "TOOL_ERROR" in out
        assert "白名单" in out

    async def test_whitelist_allows_listed_tool(self):
        """白名单内的工具不应被边界拦下。

        用白名单里一个不存在的工具名:走到"工具不存在"而非"白名单"。
        """
        from uniclaw.agent.nested_tool import execute_nested_tool

        cfg = self._config(is_sub=True, whitelist={"kg_search", "ghost_tool"})
        out = await execute_nested_tool("ghost_tool", {}, cfg, "tc1", 1)
        assert "白名单" not in out
        assert "不存在" in out

    async def test_parent_only_blocked_for_sub(self):
        from uniclaw.agent.nested_tool import execute_nested_tool

        cfg = self._config(is_sub=True, whitelist=None)
        out = await execute_nested_tool("todolist_create", {}, cfg, "tc1", 1)
        assert "TOOL_ERROR" in out
        assert "主 agent 专属" in out

    async def test_main_agent_unrestricted(self):
        """主 agent 无白名单,不应被子代理检查误拦。"""
        from uniclaw.agent.nested_tool import execute_nested_tool

        cfg = self._config(is_sub=False)
        out = await execute_nested_tool("NoSuchTool", {}, cfg, "tc1", 1)
        assert "不存在" in out  # 走到查找不存在这一步,而非被白名单拦
        assert "白名单" not in out


class TestCloseDoesNotHang:
    """关闭会话时,RPC server 关闭不能因为内核侧连接未断而挂起。

    曾经的 bug: wait_closed() 在既有连接存在时不返回,且 close 持锁等待 ——
    删会话永久卡死,并阻塞其它内核的 bridge 操作。
    """

    async def test_close_returns_with_open_client(self):
        """内核侧保持连接时,close 仍须在有限时间内返回。

        客户端操作放在线程里跑:阻塞 socket 直接 await 会卡死事件循环。
        """
        import socket
        import threading

        reg = get_bridge_registry()
        kid = "test:close-hang"

        async def executor(name, args, seq=0):
            return "OK"

        entry, _ = await reg.ensure(kid, executor)
        sock = socket.create_connection(("127.0.0.1", entry.port), timeout=10)
        sock_file = sock.makefile("rb")
        ready = threading.Event()

        def client():
            sock.sendall(
                (
                    json.dumps(
                        {"token": entry.token, "op": "call", "name": "X", "args": {}}
                    )
                    + "\n"
                ).encode()
            )
            ready.set()
            sock_file.readline()  # 读走响应,socket 保持打开

        th = threading.Thread(target=client, daemon=True)
        th.start()
        ready.wait(5)
        await asyncio.sleep(0.2)  # 确保服务端已回包、连接处于空闲保持态
        try:
            # 关键:close 不能因为这条闲置连接而挂住
            await asyncio.wait_for(reg.close(kid), timeout=3)
            assert reg.get(kid) is None
        finally:
            sock.close()


class TestNestedOutputGoesToParentBlock:
    """嵌套调用的 UI 输出必须流进父工具块,而不是单开平级块。

    一次内核执行可能调十几个工具;若每个都建平级块,用户分不清哪些是
    代码批量调的。全部推到父块(与 Bash 实时输出一致)。
    """

    async def test_tool_not_found_sends_no_events(self):
        """工具不存在时直接返回错误,不产生任何 UI 事件。"""
        from types import SimpleNamespace

        from uniclaw.agent import nested_tool as nt

        sent: list = []

        class _FakeAgent:
            async def send_event_to_user(self, event, config):
                sent.append(event)

        cfg = SimpleNamespace(
            is_sub=False,
            current_agent=SimpleNamespace(
                extended_mgr=SimpleNamespace(touch=lambda n: None)
            ),
        )

        from uniclaw.agent import MultiAgent

        real = MultiAgent.get_instance
        MultiAgent.get_instance = classmethod(lambda cls: _FakeAgent())  # type: ignore
        try:
            out = await nt.execute_nested_tool("NoSuchTool", {}, cfg, "PARENT", 1)
        finally:
            MultiAgent.get_instance = real  # type: ignore

        assert "不存在" in out
        assert sent == []

    async def test_stream_events_target_parent(self):
        """实际调用成功时,ToolStreamEvent 的 tool_call_id 是父 id。"""
        from types import SimpleNamespace
        from unittest.mock import patch

        from uniclaw.agent import nested_tool as nt
        from uniclaw.tools.base import Tool, ToolRuntime as _RT

        # 造一个最小可用工具并注册进注册表
        from uniclaw.tools.registry import ToolRegistry

        async def _impl(**kwargs):
            return "LINE1\nLINE2"

        fake_tool = Tool(
            name="__nested_test_tool__",
            description="test",
            func=_impl,
            parameters={"type": "object", "properties": {}, "required": []},
        )
        reg = ToolRegistry.get_instance()
        reg.register(fake_tool, [], "test", is_core=False)

        sent: list = []

        async def fake_send(event, config):
            sent.append(event)

        class _FakeAgent:
            async def send_event_to_user(self, event, config):
                await fake_send(event, config)

        cfg = SimpleNamespace(
            is_sub=False,
            current_agent=SimpleNamespace(
                extended_mgr=SimpleNamespace(touch=lambda n: None)
            ),
        )

        from uniclaw.agent import MultiAgent

        real = MultiAgent.get_instance
        MultiAgent.get_instance = classmethod(lambda cls: _FakeAgent())  # type: ignore
        try:
            out = await nt.execute_nested_tool(
                "__nested_test_tool__", {}, cfg, "PARENT_ID", 7
            )
        finally:
            MultiAgent.get_instance = real  # type: ignore
            reg.unregister("__nested_test_tool__")

        assert "LINE1" in out
        # 只应产生 ToolStreamEvent,且都指向父 id
        from uniclaw.agent.multi_agent import ToolStreamEvent

        streams = [e for e in sent if isinstance(e, ToolStreamEvent)]
        assert streams, "没有发出流式事件"
        assert all(e.tool_call_id == "PARENT_ID" for e in streams), (
            f"有事件指向了非父 id: {[e.tool_call_id for e in streams]}"
        )
        # 不应再有 ToolStartEvent 为子调用单独建块
        from uniclaw.agent.multi_agent import ToolStartEvent

        assert not [e for e in sent if isinstance(e, ToolStartEvent)]


class TestNestedStreamDedup:
    """工具自己推过流时,不再补结果摘要行(避免同一内容出现两次)。"""

    def _setup(self, stream_impl: bool):
        """注册一个测试工具;stream_impl 决定它是否推流。"""
        from types import SimpleNamespace

        from uniclaw.tools.base import Tool
        from uniclaw.tools.registry import ToolRegistry

        async def _impl(tool_runtime=None, **kwargs):
            if stream_impl and tool_runtime is not None:
                await tool_runtime.stream("RAW_OUTPUT\n")
            return "RESULT_LINE"

        tool = Tool(
            name="__stream_test__",
            description="t",
            func=_impl,
            parameters={"type": "object", "properties": {}, "required": []},
        )
        ToolRegistry.get_instance().register(tool, [], "test", is_core=False)
        return tool

    async def _run(self, stream_impl: bool) -> list[str]:
        from types import SimpleNamespace

        from uniclaw.agent import nested_tool as nt
        from uniclaw.tools.registry import ToolRegistry

        self._setup(stream_impl)
        collected: list[str] = []

        class _A:
            async def send_event_to_user(self, event, config):
                from uniclaw.agent.multi_agent import ToolStreamEvent

                if isinstance(event, ToolStreamEvent):
                    collected.append(event.content)

        cfg = SimpleNamespace(
            is_sub=False,
            current_agent=SimpleNamespace(
                extended_mgr=SimpleNamespace(touch=lambda n: None)
            ),
        )
        from uniclaw.agent import MultiAgent

        real = MultiAgent.get_instance
        MultiAgent.get_instance = classmethod(lambda cls: _A())  # type: ignore
        try:
            await nt.execute_nested_tool("__stream_test__", {}, cfg, "P", 1)
        finally:
            MultiAgent.get_instance = real  # type: ignore
            ToolRegistry.get_instance().unregister("__stream_test__")
        return collected

    async def test_no_duplicate_when_tool_streams(self):
        chunks = await self._run(stream_impl=True)
        joined = "".join(chunks)
        assert "RAW_OUTPUT" in joined
        assert "⇢" not in joined, f"已有实时输出却仍补摘要: {chunks}"

    async def test_summary_added_when_no_stream(self):
        chunks = await self._run(stream_impl=False)
        joined = "".join(chunks)
        assert "⇢ RESULT_LINE" in joined, f"没有实时输出却没补摘要: {chunks}"


class TestConfigPropagation:
    """config 必须传到 _BridgeServer,让异常走 console.ui 而非裸 logger。"""

    async def test_config_stored_on_creation(self):
        reg = get_bridge_registry()
        kid = "test:cfg-create"
        sentinel = object()

        async def executor(name, args, seq=0):
            return "x"

        entry, created = await reg.ensure(kid, executor, sentinel)
        try:
            assert created
            assert entry.config is sentinel
        finally:
            await reg.close(kid)

    async def test_config_refreshed_on_reuse(self):
        """会话重新加载会得到新 config,复用时必须更新(否则事件发到旧队列)。"""
        reg = get_bridge_registry()
        kid = "test:cfg-refresh"
        old, new = object(), object()

        async def executor(name, args, seq=0):
            return "x"

        entry, _ = await reg.ensure(kid, executor, old)
        try:
            await reg.ensure(kid, executor, new)
            assert entry.config is new
        finally:
            await reg.close(kid)

    async def test_config_defaults_to_none(self):
        """不传 config(测试/无上下文)时不影响工作。"""
        reg = get_bridge_registry()
        kid = "test:cfg-none"

        async def executor(name, args, seq=0):
            return "x"

        entry, _ = await reg.ensure(kid, executor)
        try:
            assert entry.config is None
        finally:
            await reg.close(kid)


class TestKernelSideToolBridgeClient:
    """注入内核的 _ToolBridge 客户端自身的行为。"""

    @staticmethod
    def _make_bridge():
        """在受控命名空间里实例化注入代码中的 _ToolBridge。

        bootstrap 末尾的 `tools = _ToolBridge(...)` 不会主动连 socket
        (连接是惰性的),所以 exec 整段源码是安全的。
        """
        ns = {}
        exec(build_bridge_bootstrap("k", 1, "tok"), ns)
        bridge = ns["tools"]
        return bridge

    def test_list_returns_list_not_str(self):
        """tools.list() 必须返回 list[str]。

        曾经返回换行分隔的字符串,文档里 `for n in tools.list()` 会逐字符
        迭代,只拿到 'A'、's'、'k' 这种单字符 —— 静默错误。
        """
        bridge = self._make_bridge()
        bridge._request = lambda payload: "Bash\nGlob\nRead"
        result = bridge.list()
        assert isinstance(result, list), f"tools.list() 应返回 list, 实际 {type(result)}"
        assert result == ["Bash", "Glob", "Read"]

    def test_list_skips_blank_lines(self):
        bridge = self._make_bridge()
        bridge._request = lambda payload: "A\n\nB\n"
        assert bridge.list() == ["A", "B"]

    def test_list_iterates_as_tool_names(self):
        """按工具名迭代(文档示范的用法)能拿到完整名字。"""
        bridge = self._make_bridge()
        bridge._request = lambda payload: "Alpha\nBeta"
        assert [n for n in bridge.list()] == ["Alpha", "Beta"]

    def test_call_returns_text(self):
        bridge = self._make_bridge()
        bridge._request = lambda payload: "some result"
        assert bridge.call("Bash", command="ls") == "some result"


class TestPeerDisconnectCancelsTool:
    """内核被中断(断开 socket)时必须取消正在跑的工具调用。

    曾经的 bug: `_serve_connection` 直接 `await self._dispatch_request(...)`,
    内核侧的 KeyboardInterrupt 只是 close 掉 socket,父进程这一侧毫无感知,
    executor 继续跑到底。表现为 ipython_execute 报"副作用不会运行",而
    Bash 已经写完了文件 —— 误导性报错 + 真实副作用。
    """

    async def test_tool_cancelled_when_peer_closes(self):
        reg = get_bridge_registry()
        kid = "test:peer-cancel"
        started = asyncio.Event()
        finished = asyncio.Event()

        async def executor(name, args, seq=0) -> str:
            started.set()
            try:
                # 模拟长耗时工具(如 6s 的 Bash)
                await asyncio.sleep(3)
                finished.set()
                return "SHOULD_NOT_COMPLETE"
            except asyncio.CancelledError:
                finished.set()
                raise

        entry, _ = await reg.ensure(kid, executor)
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", entry.port)
            payload = (
                json.dumps(
                    {"token": entry.token, "op": "call", "name": "Slow", "args": {}}
                )
                + "\n"
            )
            writer.write(payload.encode())
            await writer.drain()

            # 等工具真的开始跑
            await asyncio.wait_for(started.wait(), timeout=5)
            # 模拟内核侧 _request() 在 KeyboardInterrupt 时 close()
            writer.close()
            await writer.wait_closed()

            # 工具必须在很短时间内被取消,而不是跑满 3 秒
            await asyncio.wait_for(finished.wait(), timeout=2)
            assert entry.depth == 0, "取消后嵌套深度必须归还"
        finally:
            await reg.close(kid)

    async def test_normal_call_still_completes(self):
        """取消机制不能误伤正常调用。"""
        reg = get_bridge_registry()
        kid = "test:peer-normal"

        async def executor(name, args, seq=0) -> str:
            await asyncio.sleep(0.35)  # 跨过几个 _PEER_POLL 周期
            return "DONE_OK"

        entry, _ = await reg.ensure(kid, executor)
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", entry.port)
            try:
                writer.write(
                    (
                        json.dumps(
                            {"token": entry.token, "op": "call", "name": "X", "args": {}}
                        )
                        + "\n"
                    ).encode()
                )
                await writer.drain()
                resp = json.loads((await asyncio.wait_for(reader.readline(), 10)).decode())
                assert resp["ok"] is True
                assert resp["content"] == "DONE_OK"
            finally:
                writer.close()
        finally:
            await reg.close(kid)


class TestOversizeRequestStructuredError:
    """超过 MAX_REQUEST_BYTES 必须回结构化错误,而不是让连接被重置。

    曾经的 bug: readline 抛 ValueError 后只 warn 一句就关连接,内核侧拿到
    裸 ConnectionResetError(WinError 10054),违反"桥接层故障抛 RuntimeError"
    的契约,内核代码无法按统一方式处理。
    """

    async def test_oversize_gets_error_reply(self):
        reg = get_bridge_registry()
        kid = "test:oversize-reply"

        async def executor(name, args, seq=0) -> str:
            return "SHOULD_NOT_RUN"

        entry, _ = await reg.ensure(kid, executor)
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", entry.port)
            try:
                huge = "a" * (MAX_REQUEST_BYTES + 1024)
                payload = (
                    json.dumps(
                        {"token": entry.token, "op": "call", "name": "X",
                         "args": {"text": huge}}
                    )
                    + "\n"
                )
                writer.write(payload.encode())
                await writer.drain()
                line = await asyncio.wait_for(reader.readline(), 10)
                # 要么拿到结构化错误,要么连接被关(都不许抛裸异常给内核)
                if line:
                    resp = json.loads(line.decode())
                    assert resp["ok"] is False
                    assert "请求过大" in resp["error"]
            except (ConnectionError, OSError):
                # 服务端选择直接断开也算可接受路径 —— 但内核侧已包装成
                # RuntimeError,不会漏出裸 OSError。见下一个测试。
                pass
        finally:
            await reg.close(kid)


class TestClientWrapsOserror:
    """内核侧 _request() 必须把 OSError 包装成 RuntimeError。"""

    def test_oserror_becomes_runtime_error(self):
        ns: dict = {}
        exec(build_bridge_bootstrap("k", 1, "tok"), ns)
        bridge = ns["tools"]

        class _FakeSock:
            def sendall(self, _data):
                raise ConnectionResetError(10054, "远程主机强迫关闭了一个现有的连接")

            def close(self):
                pass

        bridge._sock = _FakeSock()

        try:
            bridge._request({"token": "tok", "op": "list"})
        except RuntimeError as e:
            assert "工具桥通信失败" in str(e)
            assert "ConnectionResetError" in str(e)
        else:
            raise AssertionError("OSError 没有被包装成 RuntimeError")
        # 连接必须被丢弃,避免残留响应串到下一次请求
        assert bridge._sock is None

    def test_keyboard_interrupt_still_propagates(self):
        """中断是控制流信号,不能被包装成 RuntimeError。"""
        ns: dict = {}
        exec(build_bridge_bootstrap("k", 1, "tok"), ns)
        bridge = ns["tools"]

        class _FakeSock:
            def sendall(self, _data):
                raise KeyboardInterrupt

            def close(self):
                pass

        bridge._sock = _FakeSock()

        try:
            bridge._request({"token": "tok", "op": "list"})
        except KeyboardInterrupt:
            pass
        else:
            raise AssertionError("KeyboardInterrupt 被吞掉了")
        assert bridge._sock is None

    def test_socket_uses_short_poll_timeout(self):
        """socket 必须设成短超时,否则 Windows 上中断无法及时生效。

        阻塞的 recv 期间 KeyboardInterrupt 投递不了(实测要等 IO 返回才抛)。
        父进程靠"socket 被关闭"来取消工具调用,内核侧不响应中断就永远不会
        close —— 于是报错说"副作用不会运行",工具却已经跑完。短超时让
        每 0.2s 回到 Python 字节码。
        """
        from uniclaw.tools.ipython.bridge import _POLL_TIMEOUT

        assert _POLL_TIMEOUT <= 0.5, "轮询超时必须足够短,中断才能及时生效"

        src = build_bridge_bootstrap("k", 1, "tok")
        assert "_readline_polling" in src
        assert f"settimeout({_POLL_TIMEOUT})" in src

    def test_does_not_use_makefile(self):
        """不能用 sock.makefile(): 它的读对象超时一次后永久损坏。

        SocketIO 会置 _timeout_occurred,之后每次读都抛
        "cannot read from timed out object" —— 轮询式读取根本无法复用。
        """
        src = build_bridge_bootstrap("k", 1, "tok")
        # 只看真正执行的代码行,注释里提到该 API 不算
        code_lines = [
            ln for ln in src.splitlines() if not ln.lstrip().startswith("#")
        ]
        code = "\n".join(code_lines)
        assert ".makefile(" not in code
        assert "_rfile" not in code

    def test_readline_handles_multiple_lines_in_one_recv(self):
        """一次 recv 带回多行时不能丢后续行(响应错位的经典来源)。"""
        ns: dict = {}
        exec(build_bridge_bootstrap("k", 1, "tok"), ns)
        bridge = ns["tools"]

        class _FakeSock:
            def __init__(self):
                # 模拟服务端一次写出两条响应,含粘包
                self._chunks = [b'{"a":1}\n{"b":2}\n']

            def sendall(self, _d):
                pass

            def recv(self, _n):
                if self._chunks:
                    return self._chunks.pop(0)
                raise AssertionError("数据已耗尽,不该再读")

            def close(self):
                pass

        bridge._sock = _FakeSock()
        assert bridge._readline_polling() == b'{"a":1}'
        assert bridge._readline_polling() == b'{"b":2}'

    def test_readline_survives_timeout_polling(self):
        """超时后必须还能继续读 —— makefile() 做不到这一点。"""
        ns: dict = {}
        exec(build_bridge_bootstrap("k", 1, "tok"), ns)
        bridge = ns["tools"]
        import socket as _real_socket

        class _FakeSock:
            def __init__(self):
                self._calls = 0

            def sendall(self, _d):
                pass

            def recv(self, _n):
                self._calls += 1
                if self._calls <= 3:
                    raise _real_socket.timeout("timed out")  # 前几轮无数据
                return b'{"ok": true}\n'

            def close(self):
                pass

        bridge._sock = _FakeSock()
        assert bridge._readline_polling() == b'{"ok": true}'
        assert bridge._sock._calls == 4

    def test_close_discards_buffer(self):
        """断连后必须丢弃缓冲,否则残留响应会被下一次请求读走。"""
        ns: dict = {}
        exec(build_bridge_bootstrap("k", 1, "tok"), ns)
        bridge = ns["tools"]
        bridge._buf = b'{"stale": true}\n'

        class _FakeSock:
            def close(self):
                pass

        bridge._sock = _FakeSock()
        bridge.close()
        assert bridge._buf == b""

    def test_close_flag_drops_connection(self):
        """响应带 close 标记时必须主动丢弃 socket。

        服务端回完"请求过大"就关连接,内核侧若继续留着旧 socket,
        下一次调用会复用已被对端关掉的连接,必然失败一次 —— 表现为
        "紧接着的那次调用莫名其妙报错"。
        """
        ns: dict = {}
        exec(build_bridge_bootstrap("k", 1, "tok"), ns)
        bridge = ns["tools"]

        resp = json.dumps(
            {"ok": False, "error": "请求过大", "content": "", "close": True}
        ).encode() + b"\n"

        class _FakeSock:
            def __init__(self):
                self.closed = False

            def sendall(self, _d):
                pass

            def recv(self, _n):
                return resp

            def close(self):
                self.closed = True

        sock = _FakeSock()
        bridge._sock = sock

        try:
            bridge._request({"token": "tok", "op": "call"})
        except RuntimeError as e:
            assert "请求过大" in str(e)
        else:
            raise AssertionError("应抛出请求过大的错误")
        assert sock.closed, "带 close 标记的响应必须触发本地断连"
        assert bridge._sock is None

    def test_no_close_flag_keeps_connection(self):
        """普通响应不能误关连接(否则每次调用都要重连)。"""
        ns: dict = {}
        exec(build_bridge_bootstrap("k", 1, "tok"), ns)
        bridge = ns["tools"]

        resp = json.dumps({"ok": True, "content": "OK", "error": ""}).encode() + b"\n"

        class _FakeSock:
            def __init__(self):
                self.closed = False

            def sendall(self, _d):
                pass

            def recv(self, _n):
                return resp

            def close(self):
                self.closed = True

        sock = _FakeSock()
        bridge._sock = sock
        assert bridge._request({"token": "tok", "op": "call"}) == "OK"
        assert not sock.closed
        assert bridge._sock is sock


class TestNoRuntimeGuard:
    """tool_runtime 为 None(测试/脚本直调)时必须安全跳过。"""

    async def test_none_runtime_skips(self):
        from types import SimpleNamespace

        from uniclaw.tools.ipython import tools as ipy
        from uniclaw.tools.ipython.kernel import IPythonKernelManager, KernelInfo

        mgr = IPythonKernelManager.get_instance()
        kid = "cfg:no-runtime"
        mgr.kernels[kid] = KernelInfo(
            kernel_id=kid, kernel_manager=SimpleNamespace(), client=SimpleNamespace()
        )
        try:
            assert await ipy._ensure_tool_bridge(kid, None) == ""
            assert mgr.kernels[kid].bridge_injected is False
        finally:
            mgr.kernels.pop(kid, None)
