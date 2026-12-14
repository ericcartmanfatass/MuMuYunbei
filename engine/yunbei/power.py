from __future__ import annotations

import ctypes
import sys


ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001


class SleepGuard:
    """在执行任务的线程上阻止 Windows 自动睡眠。"""

    def __init__(self) -> None:
        self.set_state = None
        self.active = False

    def acquire(self) -> None:
        if sys.platform != "win32":
            raise OSError("此选项需要 Windows")
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.set_state = kernel32.SetThreadExecutionState
        self.set_state.argtypes = [ctypes.c_uint32]
        self.set_state.restype = ctypes.c_uint32
        if not self.set_state(ES_CONTINUOUS | ES_SYSTEM_REQUIRED):
            raise OSError(f"Windows 返回错误 {ctypes.get_last_error()}")
        self.active = True

    def release(self) -> None:
        if self.active:
            self.active = False
            if not self.set_state(ES_CONTINUOUS):
                raise OSError(f"Windows 返回错误 {ctypes.get_last_error()}")
