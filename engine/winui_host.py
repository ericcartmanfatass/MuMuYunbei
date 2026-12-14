"""WinUI 3 与 Python 任务引擎之间的本机标准流接口。"""
from __future__ import annotations

import json
import logging
import os
import queue
import sys
import threading
from dataclasses import asdict
from datetime import datetime

from yunbei import notifications as notices
from yunbei.control import RunControl
from yunbei.paths import APP_DIR as DATA

NOTICE = DATA / "notifications.bin"


def notice_request(req: dict) -> dict:
    op = req["op"]
    if op == "load":
        return {"ok": True, "settings": asdict(notices.load(NOTICE))}
    values = req["settings"]
    values["events"] = tuple(values["events"])
    settings = notices.Settings(**values)
    if op == "preview":
        return {"ok": True, "message": notices.preview(settings)}
    if op == "save":
        notices.validate(settings)
        notices.save(NOTICE, settings)
        return {"ok": True, "message": "设置已保存，当前任务也会使用新配置。"}
    if op == "test":
        notices.validate(settings, manual=True)
        ok, message = notices._deliver(settings, notices.sample())
        return {"ok": ok, "message": message}
    raise ValueError("未知通知操作。")


class NativeControl(RunControl):
    def __init__(self, host):
        self.events = host.queue
        super().__init__(host.log, host.notify_pause)

    @property
    def stage(self):
        return self._stage

    @stage.setter
    def stage(self, value):
        if getattr(self, "_stage", None) != value:
            self._stage = value
            self.events.put(("stage", value))


def task_session(wire):
    # 仅任务进程导入图像、模拟器和桌面采集组件。
    from yunbei.runtime import TaskRuntime, options_from, CONFIG_PATH, LOG_DIR
    from yunbei.mumu_manager import instance_running

    class Session(TaskRuntime):
        def __init__(self):
            self.queue = queue.SimpleQueue()
            self.closing = False
            self.control = None
            self.worker = None
            self.shared_connection = {}
            self.monitor = None
            self.vision_cache = self.vision_threads = self.vision_gpu = None
            self.notifications = notices.Notifications(NOTICE, self.queue)
            self.logger = logging.getLogger("yunbei")
            self.logger.setLevel(logging.INFO)
            handler = logging.FileHandler(LOG_DIR / f"{datetime.now():%Y-%m-%d}.log", encoding="utf-8")
            handler.setFormatter(logging.Formatter("%(asctime)s %(message)s", datefmt="%H:%M:%S"))
            self.logger.addHandler(handler)
            if self.notifications.load_error:
                self.log(self.notifications.load_error)

        def _on_mumu_connection(self, connected, path, instance):
            if self.monitor:
                self.monitor.set()
            super()._on_mumu_connection(connected, path, instance)
            if connected:
                stop = self.monitor = threading.Event()

                def health():
                    # 与原界面相同，仅连接期间低频检查，断开立即退出。
                    while not stop.wait(10):
                        if instance_running(path, instance) is False:
                            if not stop.is_set():
                                self.queue.put(("mumu_connection", (False, self._mumu_key(path, instance))))
                            return
                threading.Thread(target=health, daemon=True, name="mumu-health").start()

        def connection(self, values):
            self.shared_connection.update({k: values[k] for k in ("path", "instance", "adb_file", "adb_address")})

        def start(self, values):
            options = options_from(values)
            DATA.mkdir(parents=True, exist_ok=True)
            pending = CONFIG_PATH.with_suffix(".tmp")
            pending.write_text(json.dumps(values, ensure_ascii=False, indent=2), encoding="utf-8")
            pending.replace(CONFIG_PATH)
            self.connection(values)
            self.control = NativeControl(self)
            self.queue.put(("status", "正在连接"))
            self.worker = threading.Thread(target=self.run_worker, args=(options,), name="yunbei-run")
            self.worker.start()

        def handle(self, req):
            op = req["op"]
            active = self.worker is not None and self.worker.is_alive()
            if op == "start":
                if active:
                    return
                try:
                    self.start(req["settings"])
                except (ValueError, OSError) as exc:
                    self.queue.put(("invalid", str(exc)))
            elif op == "reload":
                try:
                    self.notifications.settings = notices.load(NOTICE)
                except (ValueError, OSError):
                    self.log("通知设置读取失败，请重新保存。")
            elif active:
                if op == "pause":
                    self.control.pause()
                    self.log("已手动暂停。")
                    self.queue.put(("status", "已暂停"))
                elif op == "resume":
                    self.connection(req["settings"])
                    self.queue.put(("status", "运行中"))
                    self.control.resume()
                elif op == "stop":
                    self.control.stop()

    host = Session()

    def output():
        while True:
            item = host.queue.get()
            if item is None:
                return
            kind, value = item
            if kind == "finished":
                host.worker.join()
            try:
                wire.write(json.dumps([kind, value], ensure_ascii=False) + "\n")
                wire.flush()
            except OSError:
                if host.control:
                    host.control.stop()
                return

    writer = threading.Thread(target=output, name="winui-events", daemon=True)
    writer.start()
    try:
        for line in sys.stdin:
            host.handle(json.loads(line))
    finally:
        host.closing = True
        if host.control:
            host.control.stop()
        if host.worker:
            host.worker.join()
        if host.monitor:
            host.monitor.set()
        host.notifications.drain()
        host.queue.put(None)
        writer.join()


def main():
    sys.stdin.reconfigure(encoding="utf-8")
    # 保留独立的协议流，第三方库的控制台输出只进诊断日志。
    with os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8", newline="\n") as wire:
        os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
        sys.stdout = sys.stderr
        if sys.argv[1:] == ["notice"]:
            try:
                reply = notice_request(json.loads(sys.stdin.readline()))
            except (json.JSONDecodeError, KeyError, TypeError, OSError):
                reply = {"ok": False, "message": "无法读取或保存通知设置，请检查 Windows 账户及配置。"}
            except ValueError as exc:
                reply = {"ok": False, "message": str(exc)}
            wire.write(json.dumps(reply, ensure_ascii=False) + "\n")
        else:
            task_session(wire)


if __name__ == "__main__":
    main()
