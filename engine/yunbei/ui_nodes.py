from __future__ import annotations

import os
import re
import subprocess
import tempfile
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree

from .control import RunControl


_NODE_READ_LOCK = threading.Lock()


class NodeReadError(RuntimeError):
    pass


class NodeUnavailable(NodeReadError):
    """当前画面的辅助控件暂时不可用，仍可用截图识别。"""

    def __init__(self, message: str, retry_after: float = 20.0):
        super().__init__(message)
        self.retry_after = retry_after


@dataclass(frozen=True)
class NodeText:
    text: str
    rect: tuple[int, int, int, int]
    description: str = ""
    clickable: bool = False


class NodeReader:
    """使用已选的 ADB 读取节点；触控和截图仍由 MuMu 处理。"""

    def __init__(self, connection: dict, control: RunControl):
        self.connection = connection
        self.control = control
        self.connected = None
        self.reported_status = set()
        self.reported_ready = False

    def _run(self, args: list[str], timeout: int = 25, *, node_operation: bool = False) -> subprocess.CompletedProcess:
        self.control.checkpoint()
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        try:
            result = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    timeout=timeout, creationflags=flags)
        except subprocess.TimeoutExpired as exc:
            if node_operation:
                raise NodeUnavailable(f"控件导出或读取超过 {timeout} 秒") from exc
            raise NodeReadError(f"运行 ADB 超过 {timeout} 秒") from exc
        except OSError as exc:
            raise NodeReadError(f"运行 ADB 失败：{exc}") from exc
        self.control.checkpoint()
        return result

    def _ensure_connected(self) -> tuple[str, str]:
        path = self.connection.get("adb_file", "").strip().strip('"')
        address = self.connection.get("adb_address", "").strip()
        if address.isdigit():
            address = f"127.0.0.1:{address}"
        if not Path(path).is_file():
            raise NodeReadError("请在助手里选择有效的 adb.exe。")
        if not re.fullmatch(r"(?:127\.0\.0\.1|localhost):\d{1,5}", address):
            raise NodeReadError("请填写本机 ADB 端口，例如 16416。")
        key = (path, address)
        if self.connected != key:
            self._run([path, "connect", address], timeout=20)
            state = self._run([path, "-s", address, "get-state"], timeout=15)
            if state.stdout.decode("utf-8", errors="replace").strip() != "device":
                details = (state.stdout + b" " + state.stderr).decode("utf-8", errors="replace").strip()
                raise NodeReadError(f"ADB 未连接到 {address}：{details}")
            self.connected = key
            self.control.log(f"控件辅助已连接：{address}；触控仍由 MuMu 原生接口执行。")
        return key

    def read(self, width: int, height: int) -> list[NodeText]:
        # 不同任务的后台读取共用 MuMu 设备，避免并发导出 UI 层级。
        with _NODE_READ_LOCK:
            self.control.checkpoint()
            return self._read(width, height)

    def _read(self, width: int, height: int) -> list[NodeText]:
        adb, serial = self._ensure_connected()
        remote = f"/data/local/tmp/yunbei_runtime_{uuid.uuid4().hex}.xml"
        dump = None
        try:
            dump = self._run([adb, "-s", serial, "shell", "uiautomator", "dump", remote], timeout=15, node_operation=True)
            dump_detail = (dump.stdout + b" " + dump.stderr).decode("utf-8", errors="replace").strip()
            if "could not get idle state" in dump_detail.lower():
                raise NodeUnavailable(f"页面持续刷新，ADB 等待页面空闲超时（导出状态 {dump.returncode}）", retry_after=60.0)
            with tempfile.TemporaryDirectory(prefix="yunbei_ui_") as tmpdir:
                local = Path(tmpdir) / "hierarchy.xml"
                pulled = self._run([adb, "-s", serial, "pull", remote, str(local)], timeout=10, node_operation=True)
                if not local.is_file() or local.stat().st_size == 0:
                    pull_detail = (pulled.stdout + b" " + pulled.stderr).decode("utf-8", errors="replace").strip()
                    detail = f"导出状态 {dump.returncode}，导出信息 {dump_detail[:300] or '无'}，读取信息 {pull_detail[:300] or '无'}"
                    connection_error = (dump_detail + " " + pull_detail).lower()
                    if "device offline" in connection_error or "no devices/emulators found" in connection_error or ("device '" in connection_error and "not found" in connection_error):
                        raise NodeReadError(f"ADB 设备连接异常：{detail}")
                    raise NodeUnavailable(f"未取得控件文件；{detail}")
                try:
                    root = ElementTree.parse(local).getroot()
                except ElementTree.ParseError as exc:
                    raise NodeUnavailable(f"控件文件格式无效：{exc}") from exc
            if root.tag != "hierarchy":
                raise NodeUnavailable("控件文件没有预期的页面结构")
            first = next(root.iter("node"), None)
            viewport = re.fullmatch(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", first.get("bounds", "")) if first is not None else None
            if not viewport:
                raise NodeUnavailable("控件窗口范围无法确认")
            vx1, vy1, vx2, vy2 = map(int, viewport.groups())
            if vx1 != 0 or vy1 != 0 or abs((vx2 - vx1) - width) > width * 0.03 or abs((vy2 - vy1) - height) > height * 0.03:
                raise NodeUnavailable(f"控件窗口范围 {vx1},{vy1}–{vx2},{vy2} 与截图 {width}×{height} 不同，可能是局部弹窗")
            if dump.returncode and dump.returncode not in self.reported_status:
                self.reported_status.add(dump.returncode)
                self.control.log(f"控件导出返回状态 {dump.returncode}；XML 已成功读取。")

            nodes = []
            for element in root.iter("node"):
                description = element.get("content-desc", "")
                text = element.get("text", "") or description
                if not text or len(text) > 200:
                    continue
                bounds = re.fullmatch(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", element.get("bounds", ""))
                if not bounds:
                    continue
                x1, y1, x2, y2 = map(int, bounds.groups())
                if x2 <= x1 or y2 <= y1 or x1 >= width or y1 >= height:
                    continue
                x2, y2 = min(x2, width), min(y2, height)
                nodes.append(NodeText(text, (x1, y1, x2 - x1, y2 - y1), description, element.get("clickable") == "true"))
            if not self.reported_ready:
                self.reported_ready = True
                self.control.log(f"控件辅助读取成功：{len(nodes)} 个带文字的有效区域。")
            return nodes
        except NodeUnavailable:
            raise
        except (OSError, NodeReadError) as exc:
            self.connected = None
            if isinstance(exc, NodeReadError):
                raise
            raise NodeReadError(f"控件读取失败：{exc}") from exc
        finally:
            try:
                subprocess.run([adb, "-s", serial, "shell", "rm", "-f", remote],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=3, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
            except (OSError, subprocess.TimeoutExpired):
                pass
