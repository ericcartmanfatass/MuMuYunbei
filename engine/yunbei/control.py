from __future__ import annotations

import threading
import time
from collections.abc import Callable


class Stopped(Exception):
    pass


class RunControl:
    def __init__(self, log: Callable[[str], None], notify_pause: Callable[[str], None]):
        self.log = log
        self.notify_pause = notify_pause
        self.stopped = threading.Event()
        self.running = threading.Event()
        self.running.set()
        self.resume_generation = 0
        self.stage = "启动任务"

    def checkpoint(self) -> None:
        while not self.running.wait(0.2):
            if self.stopped.is_set():
                raise Stopped()
        if self.stopped.is_set():
            raise Stopped()

    def sleep(self, seconds: float) -> None:
        remaining = max(0.0, seconds)
        while remaining > 0:
            self.checkpoint()
            start = time.monotonic()
            self.stopped.wait(min(0.2, remaining))
            if self.stopped.is_set():
                raise Stopped()
            if self.running.is_set():
                remaining -= time.monotonic() - start

    def pause_for_help(self, message: str) -> None:
        self.checkpoint()
        self.pause()
        self.log("需要处理，任务已暂停：" + message)
        self.notify_pause(message)
        self.checkpoint()
        self.log("继续运行，重新识别当前页面。")

    def pause(self) -> None:
        self.running.clear()

    def resume(self) -> None:
        self.resume_generation += 1
        self.running.set()

    def stop(self) -> None:
        self.stopped.set()
        self.running.set()

