from __future__ import annotations

import ctypes
import os
import random
import subprocess
import sys
import threading
import time
from ctypes import wintypes
from pathlib import Path

import cv2
import numpy as np

from .control import RunControl, Stopped
from .paths import RESOURCES
from .summary import RunSummary
from .vision import Frame, Hit, Vision, compact


class DesktopError(RuntimeError):
    pass


class BitmapInfoHeader(ctypes.Structure):
    _fields_ = [
        ("size", wintypes.DWORD), ("width", wintypes.LONG), ("height", wintypes.LONG),
        ("planes", wintypes.WORD), ("bits", wintypes.WORD), ("compression", wintypes.DWORD),
        ("image_size", wintypes.DWORD), ("xppm", wintypes.LONG), ("yppm", wintypes.LONG),
        ("used", wintypes.DWORD), ("important", wintypes.DWORD),
    ]


class BitmapInfo(ctypes.Structure):
    _fields_ = [("header", BitmapInfoHeader), ("colors", wintypes.DWORD * 3)]


class DesktopWindow:
    """读取客户端自身画面并向窗口发送鼠标消息。"""

    def __init__(self, control: RunControl):
        if sys.platform != "win32":
            raise DesktopError("电脑端签到需要在 Windows 中运行。")
        self.control = control
        self.user = ctypes.WinDLL("user32", use_last_error=True)
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.gdi = ctypes.WinDLL("gdi32", use_last_error=True)
        self.dwm = ctypes.WinDLL("dwmapi", use_last_error=True)
        self.callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        self._bind_api()
        self.hwnd = None
        self.pid = 0
        self.exe = None
        self.origin = wintypes.POINT()
        self.width = self.height = 0
        self.capture_hwnd = None
        self.capture_session = None
        self.capture_control = None
        self.capture_frame = None
        self.capture_frame_at = 0.0
        self.capture_ready = threading.Event()
        self.capture_lock = threading.Lock()
        self.last_click_at = 0.0
        self.capture_backend = None
        self.old_dpi_context = None
        if hasattr(self.user, "SetThreadDpiAwarenessContext"):
            self.user.SetThreadDpiAwarenessContext.argtypes = [ctypes.c_void_p]
            self.user.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p
            self.old_dpi_context = self.user.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))

    def _bind_api(self) -> None:
        u, k, g = self.user, self.kernel, self.gdi
        u.EnumWindows.argtypes = [self.callback_type, wintypes.LPARAM]
        u.EnumWindows.restype = wintypes.BOOL
        u.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        u.GetWindowThreadProcessId.restype = wintypes.DWORD
        u.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        u.GetWindowTextLengthW.restype = ctypes.c_int
        u.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        u.GetWindowTextW.restype = ctypes.c_int
        for name in ("IsWindow", "IsWindowVisible", "IsIconic"):
            getattr(u, name).argtypes = [wintypes.HWND]
            getattr(u, name).restype = wintypes.BOOL
        u.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        u.GetWindowRect.restype = wintypes.BOOL
        u.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        u.GetClientRect.restype = wintypes.BOOL
        u.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
        u.ClientToScreen.restype = wintypes.BOOL
        u.ScreenToClient.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
        u.ScreenToClient.restype = wintypes.BOOL
        u.ChildWindowFromPointEx.argtypes = [wintypes.HWND, wintypes.POINT, wintypes.UINT]
        u.ChildWindowFromPointEx.restype = wintypes.HWND
        u.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        u.GetAncestor.restype = wintypes.HWND
        u.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
        u.PrintWindow.restype = wintypes.BOOL
        u.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        u.PostMessageW.restype = wintypes.BOOL
        u.GetDC.argtypes = [wintypes.HWND]
        u.GetDC.restype = wintypes.HDC
        u.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
        u.ReleaseDC.restype = ctypes.c_int
        if hasattr(u, "GetDpiForWindow"):
            u.GetDpiForWindow.argtypes = [wintypes.HWND]
            u.GetDpiForWindow.restype = wintypes.UINT
        k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k.OpenProcess.restype = wintypes.HANDLE
        k.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
        k.QueryFullProcessImageNameW.restype = wintypes.BOOL
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        k.CloseHandle.restype = wintypes.BOOL
        k.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k.GetExitCodeProcess.restype = wintypes.BOOL
        g.CreateCompatibleDC.argtypes = [wintypes.HDC]
        g.CreateCompatibleDC.restype = wintypes.HDC
        g.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
        g.CreateCompatibleBitmap.restype = wintypes.HANDLE
        g.SelectObject.argtypes = [wintypes.HDC, wintypes.HANDLE]
        g.SelectObject.restype = wintypes.HANDLE
        g.GetDIBits.argtypes = [wintypes.HDC, wintypes.HANDLE, wintypes.UINT, wintypes.UINT,
                                ctypes.c_void_p, ctypes.POINTER(BitmapInfo), wintypes.UINT]
        g.GetDIBits.restype = ctypes.c_int
        g.DeleteObject.argtypes = [wintypes.HANDLE]
        g.DeleteObject.restype = wintypes.BOOL
        g.DeleteDC.argtypes = [wintypes.HDC]
        g.DeleteDC.restype = wintypes.BOOL
        self.dwm.DwmGetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
        self.dwm.DwmGetWindowAttribute.restype = ctypes.c_long

    def close(self) -> None:
        self._stop_capture()
        if self.old_dpi_context:
            self.user.SetThreadDpiAwarenessContext(self.old_dpi_context)
            self.old_dpi_context = None

    def _process_path(self, pid: int) -> Path | None:
        process = self.kernel.OpenProcess(0x1000, False, pid)
        if not process:
            return None
        try:
            size = wintypes.DWORD(32768)
            buf = ctypes.create_unicode_buffer(size.value)
            if self.kernel.QueryFullProcessImageNameW(process, 0, buf, ctypes.byref(size)):
                return Path(buf.value)
            return None
        finally:
            self.kernel.CloseHandle(process)

    def find(self, configured: Path | None = None) -> bool:
        candidates = []

        @self.callback_type
        def visit(hwnd, _):
            if not self.user.IsWindowVisible(hwnd):
                return True
            pid = wintypes.DWORD()
            self.user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            exe = self._process_path(pid.value)
            if exe is None or exe.name.lower() != "cloudmusic.exe":
                return True
            if configured and os.path.normcase(str(exe)) != os.path.normcase(str(configured)):
                return True
            rect = wintypes.RECT()
            self.user.GetWindowRect(hwnd, ctypes.byref(rect))
            width, height = rect.right - rect.left, rect.bottom - rect.top
            length = self.user.GetWindowTextLengthW(hwnd)
            title = ctypes.create_unicode_buffer(length + 1)
            self.user.GetWindowTextW(hwnd, title, len(title))
            minimized = bool(self.user.IsIconic(hwnd))
            if (width < 450 or height < 300) and not minimized:
                return True
            score = (1 if "网易云" in title.value else 0, 0 if minimized else 1, width * height)
            candidates.append((score, hwnd, pid.value, exe))
            return True

        self.user.EnumWindows(visit, 0)
        if not candidates:
            return False
        _, self.hwnd, self.pid, self.exe = max(candidates, key=lambda item: item[0])
        return True

    def _check_window(self) -> None:
        self.control.checkpoint()
        if not self.hwnd or not self.user.IsWindow(self.hwnd):
            raise DesktopError("网易云电脑客户端窗口已关闭。")
        if self.user.IsIconic(self.hwnd):
            raise DesktopError("网易云电脑客户端已最小化，请恢复窗口后继续；窗口可以被其他窗口遮挡。")

    def dpi_scale(self) -> float:
        if hasattr(self.user, "GetDpiForWindow"):
            return max(0.75, self.user.GetDpiForWindow(self.hwnd) / 96.0)
        return 1.0

    def _stop_capture(self) -> None:
        if self.capture_control is not None:
            try:
                self.capture_control.stop()
            except RuntimeError as exc:
                self.control.log(f"关闭电脑端截图通道：{exc}")
        self.capture_control = None
        self.capture_session = None
        self.capture_frame = None
        self.capture_ready.clear()

    def reset_capture(self) -> None:
        self._stop_capture()
        self.capture_hwnd = None
        self.last_click_at = 0.0

    def _start_capture(self) -> None:
        self._stop_capture()
        self.capture_hwnd = self.hwnd
        self.capture_backend = "printwindow"
        try:
            from windows_capture import WindowsCapture

            secondary = True if sys.getwindowsversion().platform_version[2] >= 26100 else None
            session = WindowsCapture(window_hwnd=int(self.hwnd), cursor_capture=False,
                                     draw_border=None, secondary_window=secondary)

            @session.event
            def on_frame_arrived(frame, capture_control):
                now = time.monotonic()
                if now - self.capture_frame_at < 0.25 and self.capture_frame_at >= self.last_click_at:
                    return
                image = frame.frame_buffer[:, :, :3].copy()
                with self.capture_lock:
                    self.capture_frame = image
                    self.capture_frame_at = now
                self.capture_ready.set()

            @session.event
            def on_closed():
                self.capture_ready.set()

            self.capture_frame_at = 0.0
            self.capture_session = session
            self.capture_control = session.start_free_threaded()
            self.capture_backend = "wgc"
            self.control.log("电脑端使用窗口后台截图；窗口被遮挡时仍可读取。")
        except (ImportError, OSError, RuntimeError, TypeError, ValueError) as exc:
            self.control.log(f"窗口后台截图组件暂不可用，尝试系统窗口截图：{exc}")

    def _window_geometry(self):
        rect = wintypes.RECT()
        origin = wintypes.POINT(0, 0)
        if not self.user.GetClientRect(self.hwnd, ctypes.byref(rect)) or not self.user.ClientToScreen(self.hwnd, ctypes.byref(origin)):
            raise DesktopError("无法读取网易云电脑客户端的位置。")
        width, height = rect.right - rect.left, rect.bottom - rect.top
        if width < 600 or height < 400:
            raise DesktopError("网易云电脑客户端窗口过小，请放大窗口后继续。")
        self.width, self.height, self.origin = width, height, origin
        return width, height, origin

    def _client_image(self, image: np.ndarray, width: int, height: int, origin: wintypes.POINT) -> np.ndarray:
        image_h, image_w = image.shape[:2]
        if (image_w, image_h) == (width, height):
            return image
        bounds = []
        extended = wintypes.RECT()
        if self.dwm.DwmGetWindowAttribute(self.hwnd, 9, ctypes.byref(extended), ctypes.sizeof(extended)) == 0:
            bounds.append(extended)
        window_rect = wintypes.RECT()
        if self.user.GetWindowRect(self.hwnd, ctypes.byref(window_rect)):
            bounds.append(window_rect)
        for rect in bounds:
            if abs(image_w - (rect.right - rect.left)) > 2 or abs(image_h - (rect.bottom - rect.top)) > 2:
                continue
            x, y = origin.x - rect.left, origin.y - rect.top
            if x >= 0 and y >= 0 and x + width <= image_w and y + height <= image_h:
                return image[y:y + height, x:x + width].copy()
        raise DesktopError("电脑客户端的截图与窗口尺寸暂未对齐，请停止调整窗口后继续。")

    def _capture_printwindow(self, width: int, height: int) -> np.ndarray:
        screen = self.user.GetDC(None)
        memory = self.gdi.CreateCompatibleDC(screen)
        bitmap = self.gdi.CreateCompatibleBitmap(screen, width, height)
        if not screen or not memory or not bitmap:
            raise DesktopError("创建电脑客户端截图失败。")
        previous = self.gdi.SelectObject(memory, bitmap)
        try:
            if not self.user.PrintWindow(self.hwnd, memory, 0x00000003):
                raise DesktopError("无法读取电脑客户端窗口画面，请检查客户端后继续。")
            self.gdi.SelectObject(memory, previous)
            previous = None
            info = BitmapInfo()
            info.header.size = ctypes.sizeof(BitmapInfoHeader)
            info.header.width, info.header.height = width, -height
            info.header.planes, info.header.bits = 1, 32
            raw = (ctypes.c_ubyte * (width * height * 4))()
            if self.gdi.GetDIBits(memory, bitmap, 0, height, raw, ctypes.byref(info), 0) != height:
                raise DesktopError("读取电脑客户端画面失败。")
            image = np.frombuffer(raw, dtype=np.uint8).reshape(height, width, 4)[:, :, :3].copy()
            if image[::8, ::8].std() < 2.0:
                raise DesktopError("电脑客户端后台截图为空，请恢复或显示窗口后继续。")
            return image
        finally:
            if previous:
                self.gdi.SelectObject(memory, previous)
            self.gdi.DeleteObject(bitmap)
            self.gdi.DeleteDC(memory)
            self.user.ReleaseDC(None, screen)

    def capture(self) -> np.ndarray:
        self._check_window()
        if self.capture_hwnd != self.hwnd:
            self._start_capture()
        if self.capture_backend == "wgc":
            deadline = time.monotonic() + (3.0 if self.capture_frame is None else 4.0)
            while True:
                self.control.checkpoint()
                with self.capture_lock:
                    image, frame_at = self.capture_frame, self.capture_frame_at
                if image is not None and frame_at >= self.last_click_at:
                    width, height, origin = self._window_geometry()
                    return self._client_image(image, width, height, origin)
                if time.monotonic() >= deadline:
                    if image is not None:
                        raise DesktopError("电脑端点击后未收到更新画面，请检查客户端是否响应，处理后继续。")
                    self.control.log("后台截图未取得画面，尝试系统窗口截图。")
                    self._stop_capture()
                    self.capture_backend = "printwindow"
                    break
                self.capture_ready.clear()
                self.capture_ready.wait(0.1)
        width, height, _ = self._window_geometry()
        return self._capture_printwindow(width, height)

    def click(self, x: int, y: int) -> None:
        self._check_window()
        old_size = (self.width, self.height)
        width, height, origin = self._window_geometry()
        if (width, height) != old_size or not (0 <= x < width and 0 <= y < height):
            raise DesktopError("电脑客户端窗口大小已改变，请停止调整窗口后继续。")
        screen_x, screen_y = origin.x + x, origin.y + y
        target = self._owned_window_at(screen_x, screen_y) or self.hwnd
        point = wintypes.POINT(screen_x, screen_y)
        if not self.user.ScreenToClient(target, ctypes.byref(point)):
            raise DesktopError("无法转换电脑客户端点击坐标。")
        while True:
            child = self.user.ChildWindowFromPointEx(target, point, 0x0001 | 0x0002 | 0x0004)
            if not child or child == target:
                break
            target = child
            point = wintypes.POINT(screen_x, screen_y)
            if not self.user.ScreenToClient(target, ctypes.byref(point)):
                raise DesktopError("无法转换电脑客户端点击坐标。")
        position = (point.x & 0xffff) | ((point.y & 0xffff) << 16)
        if not self.user.PostMessageW(target, 0x0200, 0, position):
            raise DesktopError("电脑客户端拒绝窗口鼠标消息，请手动处理后继续。")
        self.last_click_at = time.monotonic()
        if not self.user.PostMessageW(target, 0x0201, 1, position):
            raise DesktopError("电脑客户端拒绝点击，请手动处理后继续。")
        time.sleep(random.uniform(0.07, 0.13))
        if not self.user.PostMessageW(target, 0x0202, 0, position):
            raise DesktopError("电脑客户端未收到鼠标释放消息。")

    def _owned_window_at(self, x: int, y: int):
        matches = []

        @self.callback_type
        def visit(hwnd, _):
            if hwnd == self.hwnd or not self.user.IsWindowVisible(hwnd):
                return True
            if self.user.GetAncestor(hwnd, 3) != self.hwnd:
                return True
            rect = wintypes.RECT()
            if self.user.GetWindowRect(hwnd, ctypes.byref(rect)) and rect.left <= x < rect.right and rect.top <= y < rect.bottom:
                matches.append(hwnd)
                return False
            return True

        self.user.EnumWindows(visit, 0)
        return matches[0] if matches else None

    def terminate(self) -> None:
        self.control.checkpoint()
        if not self.pid or not self.exe or self.exe.name.lower() != "cloudmusic.exe":
            raise DesktopError("无法确认电脑客户端进程，已保留窗口。")
        current = self._process_path(self.pid)
        if current is None:
            return
        if os.path.normcase(str(current)) != os.path.normcase(str(self.exe)):
            raise DesktopError("电脑客户端进程已改变，请手动关闭后继续。")
        result = subprocess.run(["taskkill", "/PID", str(self.pid), "/T", "/F"],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15,
                                creationflags=subprocess.CREATE_NO_WINDOW)
        self.control.sleep(0.5)
        process = self.kernel.OpenProcess(0x1000, False, self.pid)
        if process:
            try:
                code = wintypes.DWORD()
                if self.kernel.GetExitCodeProcess(process, ctypes.byref(code)) and code.value == 259:
                    raise DesktopError(f"电脑客户端仍在运行，关闭返回码 {result.returncode}。请手动关闭后继续。")
            finally:
                self.kernel.CloseHandle(process)


def _resolve_pc_exe(value: str) -> Path | None:
    path = Path(value.strip().strip('"')).expanduser()
    if path.is_dir():
        path = path / "cloudmusic.exe"
    if path.is_file() and path.name.lower() == "cloudmusic.exe":
        return path.resolve()
    return None


def discover_pc_exe() -> Path | None:
    import winreg

    for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for key in (r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\cloudmusic.exe",
                    r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\App Paths\cloudmusic.exe"):
            try:
                with winreg.OpenKey(root, key) as item:
                    found = _resolve_pc_exe(winreg.QueryValueEx(item, "")[0])
                    if found:
                        return found
            except OSError:
                pass
        for key in (r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
                    r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"):
            try:
                with winreg.OpenKey(root, key) as parent:
                    for index in range(winreg.QueryInfoKey(parent)[0]):
                        try:
                            with winreg.OpenKey(parent, winreg.EnumKey(parent, index)) as item:
                                name = str(winreg.QueryValueEx(item, "DisplayName")[0])
                                if "网易云音乐" not in name:
                                    continue
                                found = _resolve_pc_exe(str(winreg.QueryValueEx(item, "InstallLocation")[0]))
                                if found:
                                    return found
                        except OSError:
                            continue
            except OSError:
                pass
    bases = [os.environ.get("ProgramFiles", ""), os.environ.get("ProgramFiles(x86)", ""),
             os.environ.get("LOCALAPPDATA", "")]
    for base in filter(None, bases):
        for suffix in ("NetEase/CloudMusic", "CloudMusic", "Programs/NetEase/CloudMusic"):
            found = _resolve_pc_exe(str(Path(base) / suffix))
            if found:
                return found
    return None


class PCSignIn:
    def __init__(self, directory: str, launch_timeout: int, page_timeout: int,
                 vision: Vision, control: RunControl, summary: RunSummary, log_dir: Path,
                 close_after: bool = True, review_seconds: int = 3):
        self.directory = directory
        self.launch_timeout = launch_timeout
        self.page_timeout = max(15, page_timeout)
        self.vision, self.control, self.summary, self.log_dir = vision, control, summary, log_dir
        self.close_after = close_after
        self.review_seconds = review_seconds
        self.last_image = None
        self.last_menu_text = ""
        self.launched = False
        self.clicked_sign = False
        self.clicked_checkin = False
        self.confirmed = False
        self.arrow = self._template("pc_account_arrow")
        self.toolbar_settings = self._template("pc_toolbar_settings")
        self.popup_close = self._template("pc_popup_close")
        self.window = DesktopWindow(control)

    @staticmethod
    def _template(name: str) -> np.ndarray:
        image = cv2.imdecode(np.fromfile(str(RESOURCES / f"{name}.png"), dtype=np.uint8), cv2.IMREAD_COLOR)
        if image is None:
            raise DesktopError(f"缺少电脑端识别素材 {name}.png。")
        return image

    def _pause(self, message: str) -> None:
        if self.last_menu_text:
            self.control.log("电脑签到区域识别到的文字：" + self.last_menu_text[:300])
        if self.last_image is not None:
            filename = self.log_dir / f"电脑签到需要处理_{time.strftime('%Y%m%d_%H%M%S')}.png"
            cv2.imencode(".png", self.last_image)[1].tofile(str(filename))
            message += f"\n画面已保存在：{filename}"
        self.control.pause_for_help(message)

    def _window(self, deadline: float) -> float:
        configured = _resolve_pc_exe(self.directory) if self.directory else None
        if self.directory and configured is None:
            raise DesktopError("选择的目录中没有 cloudmusic.exe；请停止任务，在电脑签到设置中重新选择目录。")
        if self.window.find(configured):
            self.control.log(f"已找到网易云电脑客户端：{self.window.exe}")
            return deadline
        exe = configured or discover_pc_exe()
        if exe is None:
            raise DesktopError("未找到网易云电脑客户端。请先手动打开客户端后继续，或停止任务并选择安装目录。")
        if not self.launched:
            self.control.log(f"正在打开网易云电脑客户端：{exe}")
            subprocess.Popen([str(exe)], cwd=str(exe.parent))
            self.launched = True
        self.control.log(f"等待电脑客户端启动，最长 {self.launch_timeout} 秒。")
        generation = self.control.resume_generation
        while True:
            self.control.checkpoint()
            if self.control.resume_generation != generation:
                generation = self.control.resume_generation
                deadline = time.monotonic() + self.launch_timeout
            if self.window.find(exe):
                self.control.log("已找到电脑客户端窗口，等待页面加载。")
                return deadline
            if time.monotonic() >= deadline:
                break
            self.control.sleep(1.0)
        raise DesktopError(f"等待 {self.launch_timeout} 秒仍未找到电脑客户端窗口，请检查客户端后继续。")

    def _read_region(self, image: np.ndarray, bounds: tuple[int, int, int, int]) -> Frame:
        x1, y1, x2, y2 = bounds
        x1, y1 = max(0, x1), max(0, y1)
        x2, y2 = min(image.shape[1], x2), min(image.shape[0], y2)
        crop = image[y1:y2, x1:x2]
        if crop.size == 0:
            return Frame(image, [])
        factor = 1.7
        enlarged = cv2.resize(crop, None, fx=factor, fy=factor, interpolation=cv2.INTER_CUBIC)
        hits = self.vision._read_text(enlarged)
        return Frame(image, [Hit(h.text, h.score, x1 + round(h.x / factor), y1 + round(h.y / factor),
                                 max(1, round(h.w / factor)), max(1, round(h.h / factor))) for h in hits])

    @staticmethod
    def _match(image: np.ndarray, template: np.ndarray, bounds: tuple[int, int, int, int], scale: float,
               threshold: float = 0.70):
        x1, y1, x2, y2 = bounds
        x1, y1 = max(0, x1), max(0, y1)
        x2, y2 = min(image.shape[1], x2), min(image.shape[0], y2)
        if x2 <= x1 or y2 <= y1:
            return None
        search = cv2.cvtColor(image[y1:y2, x1:x2], cv2.COLOR_BGR2GRAY)
        base = cv2.cvtColor(template, cv2.COLOR_BGR2GRAY)
        best = None
        for adjustment in (0.85, 1.0, 1.15):
            size = (max(6, round(base.shape[1] * scale * adjustment)), max(6, round(base.shape[0] * scale * adjustment)))
            if search.shape[1] < size[0] or search.shape[0] < size[1]:
                continue
            sample = cv2.resize(base, size, interpolation=cv2.INTER_CUBIC)
            _, score, _, point = cv2.minMaxLoc(cv2.matchTemplate(search, sample, cv2.TM_CCOEFF_NORMED))
            if best is None or score > best[0]:
                best = (score, x1 + point[0], y1 + point[1], size[0], size[1])
        return best if best and best[0] >= threshold else None

    def _arrow(self, image: np.ndarray, scale: float):
        w = image.shape[1]
        settings = self._match(image, self.toolbar_settings,
                               (int(w - 250 * scale), 0, int(w - 192 * scale), int(80 * scale)),
                               scale, 0.76)
        if settings is None:
            return None
        _, x, _, width, _ = settings
        actual_scale = width / self.toolbar_settings.shape[1]
        center = x + width / 2
        return self._match(image, self.arrow,
                           (int(center - 75 * actual_scale), 0,
                            int(center - 44 * actual_scale), int(80 * actual_scale)),
                           actual_scale, 0.76)

    def _click_arrow(self, match) -> None:
        score, x, y, w, h = match
        gray = cv2.cvtColor(self.arrow, cv2.COLOR_BGR2GRAY)
        background = float(np.median(np.concatenate((gray[0], gray[-1], gray[:, 0], gray[:, -1]))))
        mask = (gray > background + 30).astype(np.uint8)
        mask = cv2.resize(mask, (w, h), interpolation=cv2.INTER_NEAREST)
        ys, xs = np.where(mask > 0)
        if len(xs) == 0:
            raise DesktopError("无法确认头像旁箭头的线条位置。")
        index = random.randrange(len(xs))
        point_x, point_y = x + int(xs[index]), y + int(ys[index])
        self.window.click(point_x, point_y)
        self.control.log(f"已点击头像旁的箭头线条，匹配度 {score:.2f}，窗口坐标 ({point_x}, {point_y})；等待每日签到菜单。")

    def _menu(self, image: np.ndarray, arrow, scale: float):
        if arrow is None:
            return None
        _, arrow_x, _, _, _ = arrow
        frame = self._read_region(image, (int(arrow_x - 470 * scale), int(50 * scale),
                                           int(arrow_x + 40 * scale), int(400 * scale)))
        self.last_menu_text = " / ".join(h.text for h in frame.hits)
        anchor = frame.find("每日签到")
        if anchor is None:
            return None
        x1, x2 = anchor.x - 60 * scale, anchor.x + 380 * scale
        y1, y2 = anchor.y + 50 * scale, anchor.y + 155 * scale

        def in_buttons(hit: Hit) -> bool:
            x, y = hit.center
            return x1 <= x <= x2 and y1 <= y <= y2

        sign_done = next((h for h in frame.find_all("前往云贝中心") if in_buttons(h)), None)
        check_done = next((h for h in frame.find_all("查看乐签") if in_buttons(h)), None)
        sign = next((h for h in frame.find_all("签到") if in_buttons(h) and compact(h.text) in ("签到", "立即签到")), None)
        check = next((h for h in frame.find_all("打卡") if in_buttons(h) and compact(h.text) in ("打卡", "立即打卡")), None)
        return sign_done, check_done, sign, check

    def _popup(self, image: np.ndarray, scale: float) -> bool:
        h, w = image.shape[:2]
        frame = self._read_region(image, (int(w / 2 - 350 * scale), int(h * 0.20),
                                           int(w / 2 + 350 * scale), int(h * 0.85)))
        return frame.has("本月累计打卡") and frame.has("成长值")

    def _close_popup(self, image: np.ndarray, scale: float) -> None:
        h, w = image.shape[:2]
        match = self._match(image, self.popup_close,
                            (int(w / 2 + 100 * scale), int(h * 0.10),
                             int(w / 2 + 350 * scale), int(h * 0.52)), scale)
        if match is None:
            raise DesktopError("已识别乐签弹窗，但没有确认右上角关闭按钮。请关闭弹窗后继续。")
        _, x, y, width, height = match
        self.window.click(x + width // 2 + random.randint(-1, 1), y + height // 2 + random.randint(-1, 1))
        self.control.log("已点击乐签弹窗右上角关闭按钮。")

    def _click_hit(self, hit: Hit, description: str) -> None:
        x = hit.x + random.randint(max(0, round(hit.w * 0.2)), max(0, round(hit.w * 0.8)))
        y = hit.y + random.randint(max(0, round(hit.h * 0.2)), max(0, round(hit.h * 0.8)))
        self.window.click(x, y)
        self.control.log(f"已点击电脑端{description}，等待页面确认。")

    def _execute(self) -> None:
        if self.close_after and self.confirmed and self.window.pid and self.window._process_path(self.window.pid) is None:
            self.control.log("已确认电脑客户端关闭。")
            return
        deadline = time.monotonic() + self.launch_timeout
        deadline = self._window(deadline)
        menu_clicks = 0
        sign_clicks = check_clicks = close_clicks = 0
        next_click_at = 0.0
        ready_logged = False
        reviewing = False
        resume_generation = self.control.resume_generation
        while True:
            self.control.checkpoint()
            if self.control.resume_generation != resume_generation:
                resume_generation = self.control.resume_generation
                deadline = time.monotonic() + (self.page_timeout if ready_logged else self.launch_timeout)
                menu_clicks = sign_clicks = check_clicks = close_clicks = 0
                reviewing = False
                next_click_at = 0.0
            image = self.window.capture()
            self.last_image = image
            scale = self.window.dpi_scale()
            arrow = self._arrow(image, scale)
            if arrow and not ready_logged:
                reviewing = False
                self.control.log("电脑客户端页面已加载，开始识别签到状态。")
                ready_logged = True
                deadline = time.monotonic() + self.page_timeout
            menu = self._menu(image, arrow, scale)
            popup = menu is None and self._popup(image, scale)
            if reviewing:
                # 复核时只读取状态，保留已经用过的点击次数。
                if menu is not None:
                    sign_done, check_done, sign, check = menu
                    ready = ((sign_done and check_done) or
                             (not sign_done and sign and sign_clicks < 2) or
                             (sign_done and not check_done and check and check_clicks < 2))
                elif popup:
                    ready = close_clicks < 2
                else:
                    ready = arrow and menu_clicks < 2
                if ready:
                    self.control.log("复核已确认电脑客户端当前状态，继续签到流程。")
                    reviewing = False
                    deadline = time.monotonic() + self.page_timeout
            if menu is not None:
                sign_done, check_done, sign, check = menu
                if sign_done:
                    if self.summary.pc_sign_state == "未确认":
                        self.control.log("已确认电脑端每日签到完成。")
                    self.summary.pc_sign_state = "本次已签到" if self.clicked_sign else "今日已签到"
                if check_done:
                    if self.summary.pc_checkin_state == "未确认":
                        self.control.log("已确认电脑端乐签打卡完成。")
                    self.summary.pc_checkin_state = "本次已打卡" if self.clicked_checkin else "今日已打卡"
                if sign_done and check_done:
                    self.control.log("已确认‘前往云贝中心’和‘查看乐签’，两项均已完成。")
                    self.confirmed = True
                    if self.close_after:
                        self.control.log("正在关闭网易云电脑客户端。")
                        self.window.terminate()
                        self.control.log("网易云电脑客户端已关闭。")
                    else:
                        self.control.log("已按设置保留网易云电脑客户端。")
                    return
                now = time.monotonic()
                if now >= next_click_at:
                    if not sign_done and sign and sign_clicks < 2:
                        self._click_hit(sign, "每日签到")
                        self.clicked_sign = True
                        sign_clicks += 1
                        next_click_at = now + 3.0
                        deadline = now + self.page_timeout
                    elif sign_done and not check_done and check and check_clicks < 2:
                        self._click_hit(check, "黑胶乐签打卡")
                        self.clicked_checkin = True
                        check_clicks += 1
                        next_click_at = now + 3.0
                        deadline = now + self.page_timeout
            elif popup:
                if time.monotonic() >= next_click_at and close_clicks < 2:
                    self._close_popup(image, scale)
                    close_clicks += 1
                    menu_clicks = 0
                    next_click_at = time.monotonic() + 2.0
                    deadline = time.monotonic() + self.page_timeout
            elif arrow and time.monotonic() >= next_click_at and menu_clicks < 2:
                self._click_arrow(arrow)
                menu_clicks += 1
                next_click_at = time.monotonic() + 3.0
                deadline = time.monotonic() + self.page_timeout
            if time.monotonic() >= deadline:
                if self.review_seconds and not reviewing:
                    self.control.log(f"警告：电脑客户端页面暂未确认，自动复核 {self.review_seconds} 秒。")
                    reviewing = True
                    deadline = time.monotonic() + self.review_seconds
                    self.control.sleep(0.6)
                    continue
                if not ready_logged:
                    raise DesktopError("未确认电脑客户端顶部的设置图标和头像旁箭头，请检查登录与窗口画面后继续。")
                raise DesktopError("未能确认电脑客户端的签到页面或完成状态，请检查登录和当前画面，处理后继续。")
            self.control.sleep(0.8)

    def run(self) -> None:
        try:
            while True:
                try:
                    self._execute()
                    return
                except Stopped:
                    raise
                except (DesktopError, OSError, subprocess.SubprocessError) as exc:
                    self._pause(f"电脑端签到需要处理：{exc}")
                    self.window.reset_capture()
        finally:
            self.window.close()
