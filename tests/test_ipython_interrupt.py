"""中断机制的单元测试(不启动真实内核)。"""

import asyncio
from unittest.mock import MagicMock

import pytest

from uniclaw.tools.ipython.kernel import IPythonKernelManager, KernelInfo


class TestInterruptKernel:
    async def test_idle_kernel_not_interrupted(self):
        """空闲时不能发中断 —— 会误伤紧接着的下一次执行。"""
        mgr = IPythonKernelManager.get_instance()
        info = KernelInfo(
            kernel_id="int-idle", kernel_manager=MagicMock(), client=MagicMock()
        )
        mgr.kernels["int-idle"] = info
        try:
            info.active_msg_id = ""  # 空闲
            assert await mgr.interrupt_kernel("int-idle") is False
            info.kernel_manager.interrupt_kernel.assert_not_called()
        finally:
            mgr.kernels.pop("int-idle", None)

    async def test_busy_kernel_interrupted(self):
        mgr = IPythonKernelManager.get_instance()
        info = KernelInfo(
            kernel_id="int-busy", kernel_manager=MagicMock(), client=MagicMock()
        )
        mgr.kernels["int-busy"] = info
        try:
            info.active_msg_id = "msg-1"
            assert await mgr.interrupt_kernel("int-busy") is True
            info.kernel_manager.interrupt_kernel.assert_called_once()
        finally:
            mgr.kernels.pop("int-busy", None)

    async def test_missing_kernel(self):
        from uniclaw.tools.ipython.kernel import IPythonKernelManager

        mgr = IPythonKernelManager.get_instance()
        assert await mgr.interrupt_kernel("no-such-kernel") is False

    async def test_dead_kernel_not_interrupted(self):
        mgr = IPythonKernelManager.get_instance()
        km = MagicMock()
        km.is_alive.return_value = False
        info = KernelInfo(kernel_id="int-dead", kernel_manager=km, client=MagicMock())
        mgr.kernels["int-dead"] = info
        try:
            info.active_msg_id = "msg-1"
            assert await mgr.interrupt_kernel("int-dead") is False
            km.interrupt_kernel.assert_not_called()
        finally:
            mgr.kernels.pop("int-dead", None)

    async def test_interrupt_oserror_returns_false(self):
        """进程已退出等外部原因,中断失败返回 False 而非抛异常。"""
        mgr = IPythonKernelManager.get_instance()
        km = MagicMock()
        km.is_alive.return_value = True
        km.interrupt_kernel.side_effect = OSError("process gone")
        info = KernelInfo(kernel_id="int-err", kernel_manager=km, client=MagicMock())
        mgr.kernels["int-err"] = info
        try:
            info.active_msg_id = "msg-1"
            assert await mgr.interrupt_kernel("int-err") is False
        finally:
            mgr.kernels.pop("int-err", None)


class TestActiveMsgTracking:
    async def test_active_msg_cleared_after_execute(self):
        """执行结束后 active_msg_id 必须清空,否则空闲会被误判成忙碌。"""
        from uniclaw.tools.ipython.kernel import IPythonKernelManager, KernelInfo

        mgr = IPythonKernelManager.get_instance()
        client = MagicMock()
        client.execute.return_value = "msg-x"

        def get_iopub_msg(timeout=None):
            raise RuntimeError("idle-wait-exhausted")

        client.get_iopub_msg.side_effect = get_iopub_msg
        info = KernelInfo(
            kernel_id="track-test", kernel_manager=MagicMock(), client=client
        )
        mgr.kernels["track-test"] = info
        try:
            await mgr.execute("x=1", "track-test", timeout=1)
            assert info.active_msg_id == ""
        finally:
            mgr.kernels.pop("track-test", None)

    async def test_active_msg_cleared_on_exception(self):
        """执行抛异常时也要清空。"""
        from uniclaw.tools.ipython.kernel import IPythonKernelManager, KernelInfo

        mgr = IPythonKernelManager.get_instance()
        km = MagicMock()
        km.is_alive.return_value = True
        client = MagicMock()
        client.execute.side_effect = RuntimeError("submit failed")
        info = KernelInfo(kernel_id="track-exc", kernel_manager=km, client=client)
        mgr.kernels["track-exc"] = info
        try:
            with pytest.raises(RuntimeError):
                await mgr.execute("x=1", "track-exc")
            # 提交阶段失败: active_msg_id 从未设置,应为空
            assert info.active_msg_id == ""
        finally:
            mgr.kernels.pop("track-exc", None)
