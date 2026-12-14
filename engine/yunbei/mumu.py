from __future__ import annotations

import ctypes
import os
import random
import sys
import time
from pathlib import Path

import cv2
import numpy as np

from .control import RunControl


class MuMuError(RuntimeError):
    pass


class MuMuDevice:
    """使用用户安装的 MuMu external_renderer_ipc，不启动 ADB。"""

    def __init__(self, install_dir: str, instance: int, control: RunControl, on_connection=None):
        if sys.platform != "win32":
            raise MuMuError("此控制方式需要 Windows 和 MuMu 模拟器。")
        self.root = Path(install_dir).expanduser()
        self.instance = instance
        self.control = control
        self.on_connection = on_connection
        self._reported_connected = False
        self.handle = 0
        self.display_id = 0
        self.width = 0
        self.height = 0
        self.last_input_at = 0.0
        self.directory_handle = None
        self.dll = None

    def connect(self) -> None:
        candidates = [
            self.root / "nx_device" / "15.0" / "shell" / "sdk" / "external_renderer_ipc.dll",
            self.root / "nx_device" / "12.0" / "shell" / "sdk" / "external_renderer_ipc.dll",
            self.root / "shell" / "sdk" / "external_renderer_ipc.dll",
        ]
        dll_path = next((p for p in candidates if p.is_file()), None)
        if dll_path is None:
            raise MuMuError("找不到 MuMu 的截图接口，请选择 MuMu 安装根目录。")
        self.directory_handle = os.add_dll_directory(str(dll_path.parent))
        self.dll = ctypes.CDLL(str(dll_path))
        dll = self.dll
        dll.nemu_connect.argtypes = [ctypes.c_wchar_p, ctypes.c_int]
        dll.nemu_connect.restype = ctypes.c_int
        dll.nemu_disconnect.argtypes = [ctypes.c_int]
        dll.nemu_disconnect.restype = None
        dll.nemu_capture_display.argtypes = [
            ctypes.c_int, ctypes.c_uint, ctypes.c_int,
            ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_ubyte),
        ]
        dll.nemu_capture_display.restype = ctypes.c_int
        if hasattr(dll, "nemu_get_display_id"):
            dll.nemu_get_display_id.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
            dll.nemu_get_display_id.restype = ctypes.c_int
        for name, args in (
            ("nemu_input_event_finger_touch_down", [ctypes.c_int] * 5),
            ("nemu_input_event_finger_touch_up", [ctypes.c_int] * 3),
            ("nemu_input_event_key_down", [ctypes.c_int] * 3),
            ("nemu_input_event_key_up", [ctypes.c_int] * 3),
        ):
            fn = getattr(dll, name, None)
            if fn is None:
                raise MuMuError(f"MuMu 触控接口缺少 {name}，请确认 MuMu 版本。")
            fn.argtypes = args
            fn.restype = ctypes.c_int
        self.handle = dll.nemu_connect(str(self.root), int(self.instance))
        if self.handle <= 0:
            self._connection_changed(False)
            raise MuMuError("MuMu 连接失败：请打开模拟器，确认安装目录和多开实例编号。")
        self._connection_changed(True)
        self.control.log(f"已连接 MuMu 原生接口：实例 {self.instance}。")

    def _connection_changed(self, connected: bool) -> None:
        if self.on_connection and connected != self._reported_connected:
            self.on_connection(connected, str(self.root), self.instance)
        self._reported_connected = connected

    def close(self) -> None:
        if self.handle > 0 and self.dll is not None:
            self.dll.nemu_disconnect(self.handle)
            self._connection_changed(False)
        self.handle = 0
        if self.directory_handle:
            self.directory_handle.close()
            self.directory_handle = None

    def screenshot(self) -> np.ndarray:
        self.control.checkpoint()
        if self.dll is None or not self.handle:
            raise MuMuError("尚未连接 MuMu。")
        if hasattr(self.dll, "nemu_get_display_id"):
            display = self.dll.nemu_get_display_id(self.handle, b"default", 0)
            if display >= 0:
                self.display_id = display
        width, height = ctypes.c_int(), ctypes.c_int()
        ret = self.dll.nemu_capture_display(
            self.handle, self.display_id, 0, ctypes.byref(width), ctypes.byref(height), None
        )
        if ret or width.value <= 0 or height.value <= 0:
            self._connection_changed(False)
            raise MuMuError(f"获取模拟器画面失败（错误码 {ret}）。")
        self.width, self.height = width.value, height.value
        size = self.width * self.height * 4
        buffer = (ctypes.c_ubyte * size)()
        ret = self.dll.nemu_capture_display(
            self.handle, self.display_id, size, ctypes.byref(width), ctypes.byref(height), buffer
        )
        if ret:
            self._connection_changed(False)
            raise MuMuError(f"读取模拟器画面失败（错误码 {ret}）。")
        rgba = np.frombuffer(buffer, dtype=np.uint8).reshape((self.height, self.width, 4))
        self._connection_changed(True)
        return cv2.cvtColor(np.flipud(rgba), cv2.COLOR_RGBA2BGR)

    def _down(self, x: int, y: int) -> None:
        ret = self.dll.nemu_input_event_finger_touch_down(self.handle, self.display_id, 1, int(x), int(y))
        if ret:
            self._connection_changed(False)
            raise MuMuError(f"MuMu 按下失败（错误码 {ret}）。")

    def _up(self) -> None:
        ret = self.dll.nemu_input_event_finger_touch_up(self.handle, self.display_id, 1)
        if ret:
            self._connection_changed(False)
            raise MuMuError(f"MuMu 抬起失败（错误码 {ret}）。")

    def tap(self, rect: tuple[int, int, int, int]) -> tuple[int, int]:
        self.control.checkpoint()
        x, y, w, h = rect
        if w <= 0 or h <= 0:
            raise MuMuError("目标点击区域无效。")
        x1 = max(0, min(self.width - 1, int(x + w * 0.22)))
        x2 = max(x1, min(self.width - 1, int(x + w * 0.78)))
        y1 = max(0, min(self.height - 1, int(y + h * 0.22)))
        y2 = max(y1, min(self.height - 1, int(y + h * 0.78)))
        point = (random.randint(x1, x2), random.randint(y1, y2))
        self._down(*point)
        try:
            time.sleep(random.uniform(0.07, 0.13))
        finally:
            self._up()
            self.last_input_at = time.monotonic()
        self.control.sleep(random.uniform(0.25, 0.5))
        return point

    def swipe(self, start: tuple[int, int], end: tuple[int, int], duration: float = 0.35) -> None:
        self.control.checkpoint()
        self._down(*start)
        try:
            steps = max(10, int(duration / 0.018))
            for i in range(1, steps + 1):
                if self.control.stopped.is_set():
                    from .control import Stopped
                    raise Stopped()
                t = i / steps
                t = t * t * (3.0 - 2.0 * t)
                x = round(start[0] + (end[0] - start[0]) * t)
                y = round(start[1] + (end[1] - start[1]) * t)
                self._down(x, y)
                time.sleep(duration / steps)
        finally:
            self._up()
            self.last_input_at = time.monotonic()
        self.control.sleep(0.7)

    def back(self) -> None:
        self.control.checkpoint()
        # external_renderer_ipc 使用 Linux KEY_BACK (158)，而非 Android keycode 4。
        code = 158
        ret = self.dll.nemu_input_event_key_down(self.handle, self.display_id, code)
        if ret:
            self._connection_changed(False)
            raise MuMuError(f"安卓返回键按下失败（错误码 {ret}）。")
        time.sleep(0.08)
        ret = self.dll.nemu_input_event_key_up(self.handle, self.display_id, code)
        if ret:
            self._connection_changed(False)
            raise MuMuError(f"安卓返回键抬起失败（错误码 {ret}）。")
        self.last_input_at = time.monotonic()
        self.control.sleep(0.7)


def common_install_paths() -> list[str]:
    roots = [os.environ.get("ProgramFiles", "C:\\Program Files"), "D:\\Program Files", "D:\\"]
    paths = []
    for base in roots:
        for suffix in ("Netease/MuMu", "Netease/MuMu Player 12", "MuMu Player 12", "MuMu"):
            path = Path(base) / suffix
            if path.is_dir():
                paths.append(str(path))
    return paths
