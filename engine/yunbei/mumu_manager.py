from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

from .control import RunControl, Stopped
from .mumu import MuMuDevice, MuMuError
from .vision import Vision


MUSIC_PACKAGE = "com.netease.cloudmusic"


class MuMuManagerError(RuntimeError):
    pass


def manager_path(install_dir: str) -> Path | None:
    root = Path(install_dir).expanduser()
    for candidate in (root / "nx_main" / "MuMuManager.exe", root / "shell" / "MuMuManager.exe",
                      root / "MuMuManager.exe"):
        if candidate.is_file():
            return candidate
    return None


def _decode(output: bytes) -> str:
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return output.decode(encoding)
        except UnicodeDecodeError:
            continue
    return output.decode("utf-8", errors="replace")


def _json(output: bytes):
    text = _decode(output).strip()
    try:
        return json.loads(text)
    except ValueError as exc:
        raise MuMuManagerError(f"MuMu 管理程序返回的数据无法识别：{text[:250]}") from exc


def _instance_data(value, instance: int) -> dict:
    if not isinstance(value, dict):
        raise MuMuManagerError("MuMu 管理程序未返回实例信息。")
    item = value.get(str(instance))
    if isinstance(item, dict):
        return item
    if any(key in value for key in ("index", "is_process_started", "active", "state")):
        return value
    message = value.get("errmsg") or value.get("error_msg")
    if message:
        raise MuMuManagerError(f"MuMu 管理程序返回：{message}")
    raise MuMuManagerError(f"未找到 MuMu 实例 #{instance}，请确认多开编号。")


class MuMuManager:
    def __init__(self, install_dir: str, instance: int):
        self.path = manager_path(install_dir)
        self.instance = int(instance)
        if self.path is None:
            raise MuMuManagerError("找不到 MuMuManager.exe，请确认 MuMu 安装根目录及版本。")

    def _run(self, args: list[str], timeout: int = 5) -> dict:
        try:
            result = subprocess.run([str(self.path), *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    timeout=timeout, cwd=str(self.path.parent), creationflags=subprocess.CREATE_NO_WINDOW)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise MuMuManagerError(f"运行 MuMu 管理程序失败：{exc}") from exc
        if result.returncode != 0:
            detail = _decode(result.stderr or result.stdout).strip()
            raise MuMuManagerError(f"MuMu 管理程序返回 {result.returncode}：{detail[:250]}")
        return _instance_data(_json(result.stdout), self.instance)

    def info(self, timeout: int = 5) -> dict:
        return self._run(["info", "-v", str(self.instance)], timeout)

    def apps(self) -> dict:
        return self._run(["control", "-v", str(self.instance), "app", "info", "-i"])

    def app_state(self) -> dict:
        return self._run(["control", "-v", str(self.instance), "app", "info", "-pkg", MUSIC_PACKAGE])

    def start_command(self, *action: str) -> subprocess.Popen:
        try:
            return subprocess.Popen([str(self.path), "control", "-v", str(self.instance), *action],
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    cwd=str(self.path.parent), creationflags=subprocess.CREATE_NO_WINDOW)
        except OSError as exc:
            raise MuMuManagerError(f"无法执行 MuMu 启动命令：{exc}") from exc

    def finish_command(self, process: subprocess.Popen, control: RunControl, deadline: float) -> None:
        remaining = max(0.0, deadline - time.monotonic())
        while process.poll() is None:
            try:
                control.checkpoint()
                if remaining <= 0:
                    process.terminate()
                    raise MuMuManagerError("MuMu 管理命令等待超时。")
                interval = min(0.2, remaining)
                control.sleep(interval)
                remaining -= interval
            except Stopped:
                process.terminate()
                raise
        out, err = process.communicate()
        if process.returncode:
            raise MuMuManagerError(f"MuMu 管理命令失败：{_decode(err or out).strip()[:250]}")
        if out.strip():
            data = _json(out)
            if isinstance(data, dict) and str(self.instance) in data:
                data = data[str(self.instance)]
            if isinstance(data, dict):
                code = data.get("errcode", data.get("error_code", 0))
                if code not in (0, "0", None):
                    raise MuMuManagerError(f"MuMu 管理命令失败：{data.get('errmsg') or data.get('error_msg') or code}")

    def command(self, control: RunControl, deadline: float, *action: str) -> None:
        self.finish_command(self.start_command(*action), control, deadline)

    def shutdown_instance(self, control: RunControl, timeout: float = 60.0) -> None:
        control.checkpoint()
        info = self.info()
        running = info.get("is_process_started")
        if running is False:
            control.log(f"MuMu 实例 #{self.instance} 已关闭。")
            return
        if running is not True:
            raise MuMuManagerError(f"无法确认 MuMu 实例 #{self.instance} 的运行状态。")

        control.log(f"任务完成，正在关闭 MuMu 实例 #{self.instance}。")
        deadline = time.monotonic() + timeout
        generation = control.resume_generation
        self.command(control, deadline, "shutdown")
        if control.resume_generation != generation:
            generation = control.resume_generation
            deadline = time.monotonic() + timeout
        last_error = ""
        while True:
            control.checkpoint()
            if control.resume_generation != generation:
                generation = control.resume_generation
                deadline = time.monotonic() + timeout
            try:
                state = self.info().get("is_process_started")
                if state is False:
                    control.log(f"已确认 MuMu 实例 #{self.instance} 关闭。")
                    return
                if state is None:
                    last_error = "管理程序未返回实例运行状态。"
            except MuMuManagerError as exc:
                last_error = str(exc)
            if time.monotonic() >= deadline:
                raise MuMuManagerError(f"等待 {int(timeout)} 秒后仍未确认实例关闭。{last_error}")
            control.sleep(1.0)

def instance_running(install_dir: str, instance: int) -> bool | None:
    """运行中低频检查；查询失败时返回未知，等待实际连接或截图结果。"""
    try:
        state = MuMuManager(install_dir, instance).info(timeout=4)
        value = state.get("is_process_started")
        return value if isinstance(value, bool) else None
    except (MuMuManagerError, OSError):
        return None


class MuMuAutoStart:
    def __init__(self, install_dir: str, instance: int, timeout: int, control: RunControl, on_connection, vision: Vision):
        self.install_dir, self.instance, self.timeout = install_dir, instance, timeout
        self.control, self.on_connection, self.vision = control, on_connection, vision
        self.manager = MuMuManager(install_dir, instance)
        self.last_image = None

    def prepare(self) -> MuMuDevice:
        deadline = time.monotonic() + self.timeout
        generation = self.control.resume_generation
        device = None
        app_launch = None
        launch = None
        try:
            info = self.manager.info()
            cold_instance = info.get("is_process_started") is False
            if info.get("is_process_started") is False:
                self.control.log(f"MuMu 实例 #{self.instance} 未启动，正在启动，最长等待 {self.timeout} 秒。")
                launch = self.manager.start_command("launch")
            elif info.get("is_process_started") is True:
                self.control.log(f"MuMu 实例 #{self.instance} 已运行，检查启动状态。")
            else:
                raise MuMuManagerError("MuMu 没有返回实例的运行状态，请检查模拟器版本。")

            last_connect_error = ""
            app_open_requested = False
            waiting_for_home = False
            while True:
                self.control.checkpoint()
                if self.control.resume_generation != generation:
                    generation = self.control.resume_generation
                    deadline = time.monotonic() + self.timeout
                if time.monotonic() >= deadline:
                    raise MuMuManagerError(f"等待 MuMu 或网易云加载超过 {self.timeout} 秒。{last_connect_error}")
                if launch is not None and launch.poll() is not None:
                    self.manager.finish_command(launch, self.control, deadline)
                    launch = None
                if app_launch is not None and app_launch.poll() is not None:
                    self.manager.finish_command(app_launch, self.control, deadline)
                    app_launch = None
                try:
                    info = self.manager.info()
                except MuMuManagerError as exc:
                    last_connect_error = str(exc)
                    self.control.sleep(1.0)
                    continue
                if info.get("is_process_started") is not True:
                    self.control.sleep(1.0)
                    continue
                if device is None:
                    candidate = MuMuDevice(self.install_dir, self.instance, self.control, self.on_connection)
                    try:
                        candidate.connect()
                        self.last_image = candidate.screenshot()
                        device = candidate
                        self.control.log("MuMu 原生接口和模拟器画面已就绪，可在后台继续。")
                    except (MuMuError, OSError) as exc:
                        candidate.close()
                        last_connect_error = str(exc)
                        self.control.sleep(1.5)
                        continue
                try:
                    apps = self.manager.apps()
                except MuMuManagerError as exc:
                    last_connect_error = str(exc)
                    self.control.sleep(1.5)
                    continue
                active = apps.get("active")
                if active == MUSIC_PACKAGE:
                    if launch is not None or app_launch is not None:
                        self.control.sleep(0.5)
                        continue
                    if cold_instance or app_open_requested:
                        if not waiting_for_home:
                            self.control.log("网易云音乐已启动，等待页面内容加载。")
                            waiting_for_home = True
                        self.last_image = device.screenshot()
                        frame = self.vision.recognize(self.last_image)
                        home = frame.has("首页") and frame.has("推荐", "搜索", "我的", "关注")
                        known = frame.has("音乐合伙人", "云贝中心", "看视频赚云贝", "今日已听", "我的云贝", "歌曲评定")
                        if not (home or known):
                            last_connect_error = "网易云音乐页面仍在加载或等待人工处理。"
                            self.control.sleep(1.5)
                            continue
                    self.control.log("已确认模拟器中的网易云音乐就绪，开始原有任务。")
                    result, device = device, None
                    return result
                if active is None:
                    last_connect_error = "暂未读取到模拟器当前应用。"
                    self.control.sleep(1.5)
                    continue
                if not app_open_requested:
                    try:
                        state = self.manager.app_state().get("state")
                    except MuMuManagerError as exc:
                        last_connect_error = str(exc)
                        self.control.sleep(1.5)
                        continue
                    if state == "not_installed":
                        raise MuMuManagerError("指定实例中没有安装网易云音乐，请先安装并登录。")
                    self.control.log("正在打开模拟器中的网易云音乐。")
                    app_launch = self.manager.start_command("app", "launch", "-pkg", MUSIC_PACKAGE)
                    app_open_requested = True
                self.control.sleep(1.5)
        finally:
            if device:
                if not self.control.stopped.is_set():
                    try:
                        self.last_image = device.screenshot()
                    except (MuMuError, OSError):
                        pass
                device.close()
            for process in (launch, app_launch):
                if process is not None and process.poll() is None:
                    process.terminate()
