from __future__ import annotations

import queue
import random
import re
import threading
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np

from .control import RunControl, Stopped
from .mumu import MuMuDevice, MuMuError
from .summary import RunSummary
from .ui_nodes import NodeReader, NodeReadError, NodeUnavailable
from .vision import Frame, Hit, RewardButton, Vision, compact


RATING_SETTLE_SECONDS = 0.8
REWARD_SETTLE_SECONDS = 3.0
REVIEW_INTERVAL = 0.6


@dataclass
class Options:
    pc_signin: bool = False
    pc_directory: str = ""
    pc_launch_timeout: int = 120
    pc_close_after: bool = True
    mumu_auto: bool = False
    mumu_start_timeout: int = 120
    mumu_close_after: bool = False
    rating: bool = True
    rating_count: int = 23
    rating_star_min: int = 1
    rating_star_max: int = 5
    rating_listen_min: int = 15
    rating_listen_max: int = 20
    explore: bool = True
    explore_min: int = 35
    explore_max: int = 40
    reserve: bool = True
    packets: bool = True
    chest: bool = True
    chest_video: bool = True
    chest_timing: str = "after_task"
    load_timeout: int = 45
    review_seconds: int = 3
    settle_seconds: int = 5
    ui_nodes: bool = False
    ocr_threads: int = 2
    use_gpu: bool = False
    prevent_sleep: bool = False


class RetryTask(Exception):
    pass


class AdResumed(Exception):
    pass


@dataclass
class _PacketRow:
    top: float
    bottom: float
    claims: tuple[tuple[int, int, int, int], ...]
    gray: tuple[float, ...]
    locked: tuple[float, ...]
    has_red: bool
    screen: tuple[int, int]
    generation: int
    finished: bool
    amount: int | None
    balance: int | None

    @property
    def gray_only(self) -> bool:
        return len(self.gray) >= 2 and not (self.claims or self.locked or self.has_red)


class Runner:
    def __init__(self, device: MuMuDevice, vision: Vision, control: RunControl, options: Options, log_dir: Path,
                 summary: RunSummary, connection: dict | None = None):
        self.device = device
        self.vision = vision
        self.control = control
        self.options = options
        self.log_dir = log_dir
        self.summary = summary
        self.last_image: np.ndarray | None = None
        self.last_frame: Frame | None = None
        self.checking_chest = False
        self.current_task: str | None = None
        self.rating_task_started = False
        self.rating_wait_target: int | None = None
        self.rating_wait_complete = False
        self.chest_pending = False
        self.node_reader = NodeReader(connection, control) if options.ui_nodes and connection is not None else None
        self.nodes = None
        self.node_reference: np.ndarray | None = None
        self.node_captured_at = 0.0
        self.node_input_at = -1.0
        self.node_generation = control.resume_generation
        self.node_report_at = 0.0
        self.ocr_report_at = 0.0
        self.gpu_reported_stages: set[str] = set()
        self.reward_report_at = 0.0
        self.node_retry_at = 0.0
        self.node_recovering = False
        self.node_failures = 0
        self.node_job = None
        self.node_results = queue.SimpleQueue()
        self.node_start_report_at = 0.0
        self.node_wait_report_at = 0.0
        self.ad_generation: int | None = None
        self.ad_stage = ""
        self.ad_landing_before: np.ndarray | None = None
        self.ad_landing_opened: np.ndarray | None = None
        self.ad_landing_seconds: int | None = None
        self.ad_direct = False
        self.ad_kind = ""
        self.ad_wait_seconds: int | None = None
        self.ad_wait_reference: np.ndarray | None = None
        self.ad_timer_area: tuple[float, float, float, float] | None = None
        self.ad_wait_complete = False
        self.ad_wait_recorded = False
        # 仅保存未决领取的行证据，不把横坐标当身份。恢复至已知页面或重试任务时保留。
        self.packet_pending: _PacketRow | None = None

    def log(self, text: str) -> None:
        self.control.log(text)

    def check_ad_resume(self) -> None:
        if self.ad_generation is None:
            return
        self.control.checkpoint()
        if self.ad_generation != self.control.resume_generation:
            raise AdResumed()

    def sleep(self, seconds: float) -> None:
        if self.ad_generation is None:
            self.control.sleep(seconds)
            return
        remaining = max(0.0, seconds)
        while remaining > 0:
            self.check_ad_resume()
            start = time.monotonic()
            self.control.sleep(min(0.2, remaining))
            self.check_ad_resume()
            remaining -= time.monotonic() - start

    def reset_ad_wait(self) -> None:
        self.ad_wait_seconds = None
        self.ad_wait_reference = None
        self.ad_timer_area = None
        self.ad_wait_complete = False
        self.ad_wait_recorded = False
        self.ad_direct = False
        self.ad_kind = ""

    def record_ad_wait(self) -> None:
        self.check_ad_resume()
        if not self.ad_wait_recorded:
            self.summary.advertisements += 1
            self.summary.mark_work()
            self.ad_wait_recorded = True
            self.log("广告阶段：已完成页面要求的等待，继续确认奖励和任务状态。")

    def recognize_frame(self, image: np.ndarray, nodes=None, reference: np.ndarray | None = None,
                        region: tuple[float, float, float, float] | None = None) -> Frame:
        started = time.monotonic()
        if region is not None:
            frame = self.vision.recognize_region(image, region)
        else:
            frame = self.vision.recognize(image, nodes, reference)
            if self.vision.looks_like_reward_popup(frame) and self.vision.reward_button(frame) is None:
                if time.monotonic() - self.reward_report_at >= 15.0:
                    self.log("奖励弹窗文字未完整识别，补充识别弹窗区域。")
                    self.reward_report_at = time.monotonic()
                frame = self.vision.enrich_reward_popup(frame)
        stages = self.vision.gpu_stages - self.gpu_reported_stages
        if stages:
            ordered = [name for name in ("文字检测", "方向分类", "文字识别") if name in stages]
            self.log(f"OCR 模型会话已启用 DirectML：{'、'.join(ordered)}；部分算子可能由 CPU 执行。")
            self.gpu_reported_stages.update(stages)
        now = time.monotonic()
        if now - started >= 1.5 and now - self.ocr_report_at >= 30.0:
            self.log(f"本次画面识别耗时 {now - started:.1f} 秒。")
            self.ocr_report_at = now
        return frame

    def pause(self, message: str) -> None:
        if self.last_frame is not None:
            recognized = " / ".join(hit.text for hit in self.last_frame.hits if hit.text.strip())
            self.log("暂停前识别到的文字：" + (recognized[:700] if recognized else "无"))
        if self.last_image is not None:
            path = self.log_dir / f"需要处理_{time.strftime('%Y%m%d_%H%M%S')}.png"
            encoded = cv2.imencode(".png", self.last_image)[1]
            encoded.tofile(str(path))
            message += f"\n画面已保存在：{path}"
        stage = self.control.stage
        if self.checking_chest:
            self.control.stage = "云贝宝箱"
        try:
            self.control.pause_for_help(message)
        finally:
            self.control.stage = stage
        self.check_ad_resume()

    def start_node_read(self, image: np.ndarray) -> None:
        job = {
            "reference": image.copy(),
            "input_at": self.device.last_input_at,
            "generation": self.control.resume_generation,
            "started": time.monotonic(),
        }
        self.node_job = job
        reader = self.node_reader
        height, width = image.shape[:2]

        def read_in_background() -> None:
            try:
                nodes = reader.read(width, height)
            except Exception as exc:
                self.node_results.put((job, None, exc))
            else:
                self.node_results.put((job, nodes, None))

        threading.Thread(target=read_in_background, name="yunbei-adb-reader", daemon=True).start()
        if time.monotonic() - self.node_start_report_at >= 30.0:
            self.log("控件辅助在后台读取；继续使用当前画面识别。")
            self.node_start_report_at = time.monotonic()

    def collect_node_read(self) -> None:
        try:
            job, nodes, error = self.node_results.get_nowait()
        except queue.Empty:
            return
        self.node_job = None
        if job["generation"] != self.control.resume_generation:
            return
        elapsed = time.monotonic() - job["started"]
        if elapsed >= 3.0:
            self.log(f"后台控件读取耗时 {elapsed:.1f} 秒。")
        if isinstance(error, NodeUnavailable):
            self.nodes = None
            self.node_reference = None
            delay = min(600.0, error.retry_after * (2 ** min(self.node_failures, 4)))
            self.node_failures += 1
            self.node_retry_at = time.monotonic() + delay
            self.node_recovering = True
            self.log(f"控件辅助暂不可用：{error}；画面识别继续，最快 {delay:g} 秒后重试。")
            return
        if isinstance(error, Stopped):
            return
        if error is not None:
            if isinstance(error, NodeReadError):
                raise error
            raise NodeReadError(f"后台控件读取失败：{error}") from error
        if job["input_at"] != self.device.last_input_at:
            return
        self.nodes = nodes
        self.node_reference = job["reference"]
        self.node_captured_at = time.monotonic()
        self.node_input_at = job["input_at"]
        self.node_retry_at = 0.0
        self.node_failures = 0
        if self.node_recovering:
            self.node_recovering = False
            self.log("控件辅助读取已恢复。")

    def observe(self, *, use_nodes: bool = True, settle_seconds: float | None = None,
                region: tuple[float, float, float, float] | None = None,
                wait_for_nodes: bool = False, reviewing: bool = False) -> Frame:
        retried_ocr = False
        while True:
            self.control.checkpoint()
            self.check_ad_resume()
            # 给点击、返回、滑动后的渲染留出时间，再截取新画面。
            settle = self.options.settle_seconds if settle_seconds is None else settle_seconds
            remaining = settle - (time.monotonic() - self.device.last_input_at)
            if remaining > 0:
                self.sleep(remaining)
            self.check_ad_resume()
            try:
                image = self.device.screenshot()
                self.last_image = image
                self.last_frame = None
                if self.node_generation != self.control.resume_generation:
                    self.node_generation = self.control.resume_generation
                    self.nodes = None
                    self.node_reference = None
                self.collect_node_read()
                if region is not None:
                    self.last_frame = self.recognize_frame(image, region=region)
                elif self.node_reader and use_nodes:
                    fresh = (self.nodes is not None and self.device.last_input_at == self.node_input_at
                             and time.monotonic() - self.node_captured_at < 10.0)
                    if not fresh:
                        self.nodes = None
                        self.node_reference = None
                        if self.node_job is None and time.monotonic() >= self.node_retry_at:
                            self.start_node_read(image)
                    if (wait_for_nodes and self.node_job is not None
                            and self.node_job["input_at"] == self.device.last_input_at
                            and self.node_job["generation"] == self.control.resume_generation):
                        # 预约主按钮需要尽量等待控件复核；超时后仍保留原有 OCR 兜底。
                        deadline = time.monotonic() + min(15.0, float(self.options.load_timeout))
                        while self.node_job is not None and time.monotonic() < deadline:
                            self.sleep(min(0.2, max(0.0, deadline - time.monotonic())))
                            self.collect_node_read()
                        if self.node_job is not None and time.monotonic() - self.node_wait_report_at >= 30.0:
                            self.log("控件仍在后台读取，本次先用画面识别确认。")
                            self.node_wait_report_at = time.monotonic()
                        image = self.device.screenshot()
                        self.last_image = image
                    if self.device.last_input_at != self.node_input_at:
                        self.nodes = None
                        self.node_reference = None
                    self.last_frame = self.recognize_frame(image, self.nodes, self.node_reference)
                    if self.last_frame.node_matches and time.monotonic() - self.node_report_at >= 30:
                        self.log(f"控件与当前画面交叉确认了 {self.last_frame.node_matches} 处文字。")
                        self.node_report_at = time.monotonic()
                else:
                    self.last_frame = self.recognize_frame(image)
                if (reviewing and self.ad_generation is not None and region is None
                        and not getattr(self.last_frame, "_reward_enriched", False)
                        and self.vision.reward_button(self.last_frame) is None):
                    self.last_frame = self.vision.enrich_reward_popup(self.last_frame)
                if self.current_task == "探索小众歌曲" and self.is_explore_page(self.last_frame):
                    progress = self.last_frame.song_progress()
                    if progress:
                        self.summary.see_explore_progress(*progress)
                balance = self.cloud_balance(self.last_frame)
                if balance is not None and self.cloud_ready(self.last_frame):
                    self.summary.see_balance(balance)
                self.check_ad_resume()
                return self.last_frame
            except NodeReadError as exc:
                self.nodes = None
                self.pause(f"控件读取失败：{exc}\n请检查 ADB 路径和地址，处理后点击继续。")
            except (MuMuError, OSError) as exc:
                self.pause(f"截图或文字识别失败：{exc}\n请处理后点击继续。")
            except (RuntimeError, cv2.error) as exc:
                if not reviewing and not retried_ocr and self.options.review_seconds:
                    retried_ocr = True
                    self.log(f"警告：画面识别中断，{self.options.review_seconds} 秒后重新截图识别。")
                    self.sleep(self.options.review_seconds)
                    self.vision.refresh_ocr()
                    continue
                self.pause(f"文字识别失败：{exc}\n请处理后点击继续。")

    def is_loading(self, frame: Frame) -> bool:
        if not frame.has("加载中", "正在加载", "加载中...", "请稍候", "请稍等", "loading"):
            return False
        # 被遮住的列表可能仍显示“加载中”。前景奖励卡片已有完整按钮时优先处理它。
        return self.ad_generation is None or self.vision.reward_button(frame) is None

    def _review_deadline(self, description: str) -> float | None:
        seconds = self.options.review_seconds
        if not seconds:
            return None
        self.log(f"警告：{description}暂未确认，自动复核，最长 {seconds} 秒。")
        self.vision.refresh_ocr()
        return time.monotonic() + seconds

    def _review(self, predicate, description: str, *, use_nodes: bool = False,
                required_confirmations: int = 1) -> Frame | None:
        """只截取新画面并检查条件。命中后由原流程决定下一步操作。"""
        deadline = self._review_deadline(description)
        if deadline is None:
            return None
        generation = self.control.resume_generation
        confirmed = 0
        while True:
            self.sleep(min(REVIEW_INTERVAL, max(0.0, deadline - time.monotonic())))
            frame = self.observe(use_nodes=use_nodes, settle_seconds=0, reviewing=True)
            if generation != self.control.resume_generation:
                raise RetryTask()
            if not self.is_loading(frame) and predicate(frame):
                confirmed += 1
                if confirmed >= required_confirmations:
                    self.log(f"复核已确认{description}，继续运行。")
                    return frame
            else:
                confirmed = 0
            if time.monotonic() >= deadline and not confirmed:
                return None

    def wait_for(self, predicate, description: str, *, manual_override: str | None = None,
                 use_nodes: bool = True, settle_seconds: float | None = None,
                 required_confirmations: int = 2, timeout: float | None = None,
                 review_predicate=None, interval: float = 0.8) -> Frame | None:
        limit = float(self.options.load_timeout if timeout is None else timeout)
        while True:
            start = time.monotonic()
            generation = self.control.resume_generation
            last_input = self.device.last_input_at
            confirmed = 0
            misses = 0
            next_with_nodes = False
            self.log(f"等待{description}，最长 {limit:g} 秒。")
            while True:
                with_nodes = bool(use_nodes and self.node_reader and next_with_nodes)
                frame = self.observe(use_nodes=with_nodes, settle_seconds=settle_seconds)
                resumed = generation != self.control.resume_generation
                if resumed:
                    generation = self.control.resume_generation
                    start = time.monotonic()
                    confirmed = 0
                    misses = 0
                    next_with_nodes = False
                loading = self.is_loading(frame)
                ready = not loading and predicate(frame)
                if ready:
                    confirmed += 1
                    misses = 0
                    # 控件辅助确认的目标，下一帧继续用控件复核。
                    next_with_nodes = with_nodes
                    if confirmed >= required_confirmations:
                        self.log(f"已确认{description}，耗时 {time.monotonic() - start:.1f} 秒。")
                        return frame
                else:
                    confirmed = 0
                    if resumed:
                        self.log("手动处理后页面状态已变化，重新识别当前任务。")
                        raise RetryTask()
                    if loading or with_nodes:
                        misses = 0
                        next_with_nodes = False
                    else:
                        misses += 1
                        next_with_nodes = bool(use_nodes and self.node_reader and misses >= 2
                                               and time.monotonic() - start >= 2.0)
                if self.device.last_input_at != last_input:
                    last_input = self.device.last_input_at
                    start = time.monotonic()
                    confirmed = 0
                    misses = 0
                    next_with_nodes = False
                if time.monotonic() - start >= limit and confirmed == 0:
                    break
                self.sleep(interval)
            reviewed = self._review(review_predicate or predicate, description, use_nodes=use_nodes,
                                    required_confirmations=required_confirmations)
            if reviewed is not None:
                return reviewed
            extra = f"并复核 {self.options.review_seconds} 秒" if self.options.review_seconds else ""
            message = f"等待 {limit:g} 秒{extra}后仍未确认{description}。"
            self.pause(message + (manual_override or "请检查模拟器当前画面，处理后点击继续。"))
            if manual_override:
                return None
            self.log("已从暂停恢复，重新判断当前任务和页面。")
            raise RetryTask()

    def tap(self, rect: tuple[int, int, int, int], description: str, *, report_coordinates: bool = False) -> None:
        try:
            self.check_ad_resume()
            x, y = self.device.tap(rect)
            self.check_ad_resume()
            if report_coordinates:
                description += f"（触点 {x},{y}；画面 {self.device.width}×{self.device.height}；屏幕 {self.device.display_id}）"
            self.log(description)
        except MuMuError as exc:
            self.pause(f"{description}失败：{exc}\n请处理后点击继续，程序会重新识别当前任务。")
            raise RetryTask() from exc

    def tap_hit(self, hit: Hit, description: str) -> None:
        self.tap(hit.rect, description)

    def swipe_page(self, upward: bool = True) -> None:
        self.check_ad_resume()
        w, h = self.device.width, self.device.height
        x = int(w * random.uniform(0.67, 0.78))
        y1, y2 = (int(h * 0.78), int(h * 0.39)) if upward else (int(h * 0.38), int(h * 0.76))
        self.device.swipe((x, y1), (x + random.randint(-int(w * 0.015), int(w * 0.015)), y2), random.uniform(0.32, 0.48))
        self.check_ad_resume()

    def _scroll_view_changed(self, before: Frame, after: Frame) -> bool:
        def content(frame: Frame) -> np.ndarray:
            image = frame.image[int(frame.h * 0.16):int(frame.h * 0.88), int(frame.w * 0.04):int(frame.w * 0.96)]
            return cv2.resize(image, (120, 180), interpolation=cv2.INTER_AREA)
        return float(np.mean(cv2.absdiff(content(before), content(after)))) >= 2.5

    def find_on_scrolling_page(self, predicate, description: str, page_name: str, *,
                               guard=None, toward_bottom_first: bool = True, max_swipes: int = 10,
                               initial_frame: Frame | None = None, use_nodes: bool = True,
                               confirm_with_nodes: bool = False,
                               settle_seconds: float | None = None, required_confirmations: int = 2,
                               search_window: float | None = None) -> Frame:
        """先检查当前画面，再向两个方向逐屏寻找；暂停后重新检查当前画面。"""
        def refresh_page() -> Frame:
            if page_name == "云贝中心":
                return self.wait_cloud_entry()
            return self.wait_for(lambda f: bool(f.hits) and (not guard or guard(f)), f"{page_name}加载完成",
                                 use_nodes=use_nodes, settle_seconds=settle_seconds,
                                 required_confirmations=required_confirmations)

        def inspect_view(frame: Frame) -> tuple[Frame, bool]:
            # 当前屏幕先等待一段时间，多次识别后再决定是否滚动。
            window = search_window if search_window is not None else min(6.0, max(3.0, self.options.load_timeout / 8.0))
            deadline = time.monotonic() + window
            generation = self.control.resume_generation
            confirmed = 0
            while True:
                self.control.checkpoint()
                if generation != self.control.resume_generation:
                    generation = self.control.resume_generation
                    frame = refresh_page()
                    deadline = time.monotonic() + window
                    confirmed = 0
                if self.is_loading(frame) or (guard and not guard(frame)):
                    frame = refresh_page()
                    deadline = time.monotonic() + window
                    confirmed = 0
                    continue
                matched = bool(predicate(frame))
                if matched:
                    confirmed += 1
                    if confirmed >= required_confirmations:
                        return frame, True
                else:
                    confirmed = 0
                if time.monotonic() >= deadline:
                    return frame, False
                self.sleep(0.8)
                needs_nodes = (not matched or confirm_with_nodes
                               or bool(frame.node_matches or frame.button_nodes or frame.node_ad_close))
                frame = self.observe(use_nodes=use_nodes and needs_nodes, settle_seconds=settle_seconds,
                                     wait_for_nodes=confirm_with_nodes and use_nodes)

        while True:
            frame, found = inspect_view(initial_frame if initial_frame is not None else refresh_page())
            initial_frame = None
            if found:
                self.log(f"找到{description}。")
                return frame
            directions = (True, False) if toward_bottom_first else (False, True)
            for direction_index, toward_bottom in enumerate(directions):
                unchanged = 0
                limit = max_swipes if direction_index == 0 else max_swipes * 2
                for step in range(1, limit + 1):
                    self.log(f"查找{description}：向{'下' if toward_bottom else '上'}滚动第 {step} 次。")
                    self.swipe_page(toward_bottom)
                    after, found = inspect_view(refresh_page())
                    if found:
                        self.log(f"找到{description}。")
                        return after
                    unchanged = 0 if self._scroll_view_changed(frame, after) else unchanged + 1
                    frame = after
                    if unchanged >= 2:
                        self.log(f"{page_name}向{'下' if toward_bottom else '上'}已无明显移动，换方向继续查找。")
                        break
            reviewed = self._review(lambda f: (not guard or guard(f)) and predicate(f), description,
                                    use_nodes=use_nodes, required_confirmations=required_confirmations)
            if reviewed is not None:
                return reviewed
            self.pause(f"已在{page_name}双向滚动查找，仍未找到{description}。请检查页面后继续。")

    def swipe_envelopes(self, top: float, bottom: float, toward_right: bool) -> None:
        w, h = self.device.width, self.device.height
        y = int(h * (top + bottom) / 2)
        x1, x2 = (int(w * 0.80), int(w * 0.20)) if toward_right else (int(w * 0.20), int(w * 0.80))
        self.device.swipe((x1, y), (x2, y), random.uniform(0.32, 0.48))

    def _music_task_tabs(self, frame: Frame) -> bool:
        task = frame.find("任务", area=(0.10, 0.0, 0.55, 0.18))
        square = frame.find("广场", area=(0.40, 0.0, 0.92, 0.18))
        if not task or not square:
            return False
        if task == square:
            text = compact(task.text)
            return "任务" in text and "广场" in text and text.index("任务") < text.index("广场")
        return task.center[0] < square.center[0] and abs(task.center[1] - square.center[1]) <= frame.h * 0.045

    def is_home(self, frame: Frame) -> bool:
        if frame.has("任务中心", "云贝中心", "我的云贝") or self._music_task_tabs(frame) or self.is_music_task_center(frame):
            return False
        footer_home = frame.find("首页", area=(0.0, 0.82, 0.35, 1.0))
        footer_other = frame.find("搜索", "关注", area=(0.15, 0.82, 0.85, 1.0))
        return bool(footer_home and footer_other) or (frame.has("音乐合伙人") and frame.has("首页", "推荐"))

    def is_sidebar(self, frame: Frame) -> bool:
        area = (0.0, 0.06, 0.82, 0.92)
        labels = ("我的消息", "装扮中心", "创作者中心", "最近播放", "定时关闭", "会员中心", "AI写歌")
        count = sum(bool(frame.find(label, area=area)) for label in labels)
        return bool(frame.find("我的云贝", area=area) and count >= 1) or count >= 2

    def _same_home_menu_area(self, before: np.ndarray, after: np.ndarray) -> bool:
        def crop(image: np.ndarray) -> np.ndarray:
            h, w = image.shape[:2]
            region = image[int(h * 0.04):int(h * 0.125), :int(w * 0.13)]
            return cv2.resize(region, (52, 52), interpolation=cv2.INTER_AREA)
        return float(np.mean(cv2.absdiff(crop(before), crop(after)))) < 12.0

    def is_cloud(self, frame: Frame) -> bool:
        header = frame.find("云贝中心", area=(0.14, 0.0, 0.86, 0.22))
        sections = frame.has("赚云贝", "兑好礼", "看视频赚云贝", "做任务得云贝", "预约领云贝", "限时秒杀",
                             "云贝收益", "可提现金额", "刮刮乐", "好运翻卡", "免费续会员", "云贝公益", "开箱得云贝")
        balance = any(re.fullmatch(r"\d{1,7}", compact(hit.text)) and hit.center[0] < frame.w * 0.32
                      and hit.center[1] < frame.h * 0.18 for hit in frame.hits)
        return bool(header and (sections or balance)) or (frame.has("云贝收益") and frame.has("可提现金额", "云贝好礼", "已签到"))

    def cloud_balance(self, frame: Frame) -> int | None:
        """读取标题左侧或“云贝收益”下方的余额，避开商品和弹窗数字。"""
        header = frame.find("云贝中心", area=(0.14, 0.0, 0.86, 0.20))
        values = set()
        if header:
            for hit in frame.hits:
                value = compact(hit.text).replace(",", "").replace("，", "")
                if (re.fullmatch(r"\d{1,8}", value) and hit.score >= 0.75
                        and hit.center[0] < frame.w * 0.33 and hit.center[1] < frame.h * 0.18
                        and abs(hit.center[1] - header.center[1]) <= max(frame.h * 0.025, header.h)):
                    values.add(int(value))
            if len(values) == 1:
                return next(iter(values))
        label = frame.find("云贝收益", area=(0.02, 0.05, 0.50, 0.40))
        if label and frame.find("可提现金额", area=(0.45, 0.05, 0.98, 0.40)):
            values.clear()
            for hit in frame.hits:
                value = compact(hit.text).replace(",", "").replace("，", "").rstrip(">›")
                match = re.fullmatch(r"(\d{1,8})(?:云贝|雲貝)?", value)
                if (match and hit.score >= 0.75 and hit.center[0] < frame.w * 0.48
                        and label.y + label.h <= hit.center[1] < label.y + label.h + frame.h * 0.12):
                    values.add(int(match.group(1)))
            if len(values) == 1:
                return next(iter(values))
        return None

    def is_flash_sale_popup(self, frame: Frame) -> bool:
        if frame.has("超多好物") and frame.has("秒杀", "开抢"):
            return True
        if frame.has("0元秒杀", "零元秒杀", "o元秒杀") and frame.has("超多好物", "准时开抢"):
            return True
        # 某些字体可能只读出标题的一部分；再结合右上角关闭图标确认。
        return frame.has("超多好物", "超多好货", "0元秒杀", "零元秒杀", "准时开抢") and bool(self.vision.flash_sale_close_button(frame))

    def flash_sale_list_action(self, frame: Frame) -> Hit | None:
        return frame.find("去赚云贝领取", "去赚云贝领", area=(0.10, 0.40, 0.90, 0.90))

    def is_flash_sale_list_popup(self, frame: Frame) -> bool:
        """以弹窗标题、领取入口或奖品列表交叉确认，避免把背景中的秒杀区域当弹窗。"""
        title = frame.find("0元秒杀", "零元秒杀", "o元秒杀", area=(0.08, 0.12, 0.88, 0.60))
        action = self.flash_sale_list_action(frame)
        prizes = (frame.has("看2次广告得", "看6次广告得", "看10次广告得")
                  and frame.has("现金红包", "黑胶vip天卡", "小鹿妈妈牙线"))
        return bool((title and action and title.center[1] < action.center[1])
                    or (prizes and (title or action)))

    def is_cloud_entry_popup(self, frame: Frame) -> bool:
        return bool(self.is_flash_sale_list_popup(frame) or self.is_flash_sale_popup(frame)
                    or frame.has("听歌也能", "小动物啦"))

    def popup_visible(self, frame: Frame) -> bool:
        reward_popup = frame.has("恭喜") and frame.has("获得", "开出")
        return (self.is_cloud_entry_popup(frame) or reward_popup
                or frame.has("听歌也能", "看广告额外领", "直接领取", "明日可领")
                or self.vision.reward_button(frame) is not None or self.vision.looks_like_reward_popup(frame))

    def cloud_ready(self, frame: Frame) -> bool:
        return self.is_cloud(frame) and not self.popup_visible(frame) and not self.is_loading(frame)

    def is_reservation(self, frame: Frame) -> bool:
        if self.is_cloud(frame) or self.popup_visible(frame) or self.is_loading(frame):
            return False
        anchor = frame.has("今日预约", "本轮奖励", "点击下方预约")
        steps = sum(bool(frame.find(label)) for label in ("领取云贝", "点击预约", "明日来领"))
        return bool(anchor or steps >= 2)

    def is_music_task_center(self, frame: Frame) -> bool:
        title = frame.find("任务中心", area=(0.12, 0.0, 0.88, 0.20))
        evidence = frame.has("音乐合伙人", "我的记录", "歌曲留名权", "歌曲评定", "歌曲推荐", "本期积分",
                             "评定今日歌曲", "继续评定", "开始评定")
        task_tab = frame.find("任务", area=(0.10, 0.0, 0.55, 0.18))
        distinctive = ((frame.has("音乐合伙人") and frame.has("本期积分", "我的记录", "歌曲留名权"))
                       or (frame.has("歌曲评定") and frame.has("歌曲推荐")))
        return bool(((title or self._music_task_tabs(frame)) and evidence or (task_tab and distinctive))
                    and not frame.has("评定完成"))

    def is_music_task_view(self, frame: Frame) -> bool:
        # 已确认进入任务页后，向下滚动可能让标题和积分滚出画面；固定的顶部双标签继续作为页面标志。
        return self.is_music_task_center(frame) or (self._music_task_tabs(frame) and not frame.has("评定完成"))

    def page_kind(self, frame: Frame) -> str:
        if self.is_loading(frame):
            return "加载中"
        if self.is_cloud_entry_popup(frame):
            return "云贝弹窗"
        if self.popup_visible(frame):
            return "奖励弹窗"
        if self._advert_page(frame) or frame.has("了解更多", "观看领奖励"):
            return "广告页面"
        if self.is_sidebar(frame):
            return "侧边栏"
        if self.cloud_ready(frame):
            return "云贝中心"
        if self.is_reservation(frame):
            return "预约页面"
        if self.is_music_task_center(frame):
            return "音乐合伙人任务中心"
        if self.is_home(frame):
            return "首页"
        if self.is_explore_page(frame):
            return "探索歌曲页面"
        if frame.has("周小结"):
            return "音乐合伙人周小结"
        if self._rating_screen(frame):
            return "歌曲评分页面"
        return "未知页面"

    def back_to_home(self) -> None:
        allowed = {"侧边栏", "云贝中心", "预约页面", "探索歌曲页面", "歌曲评分页面", "音乐合伙人任务中心", "音乐合伙人周小结"}
        attempts = 0
        while True:
            frame = self.wait_for(lambda f: self.page_kind(f) not in ("未知页面", "加载中"), "当前页面类型")
            kind = self.page_kind(frame)
            if kind == "首页":
                self.log("已确认网易云音乐首页。")
                return
            if kind == "云贝弹窗":
                self.wait_cloud_entry()
                continue
            if kind not in allowed:
                if self._review(lambda f: self.page_kind(f) in allowed | {"首页", "云贝弹窗"},
                                "返回首页的当前页面", required_confirmations=2):
                    continue
                self.pause(f"当前为{kind}，请处理当前弹窗或页面，回到首页后继续。")
                continue
            if attempts >= 7:
                if self._review(self.is_home, "网易云音乐首页", required_confirmations=2):
                    return
                self.pause("多次返回后仍未确认首页，请手动回到首页再点击继续。")
                attempts = 0
                continue
            self.log(f"当前为{kind}，执行安卓返回。")
            previous = frame.image.copy()
            self.device.back()
            self.wait_for(lambda f: self.page_kind(f) not in ("未知页面", "加载中")
                          and (self.page_kind(f) != kind or self._page_changed(previous, f.image)), "返回后的页面")
            attempts += 1

    def open_sidebar(self) -> Frame:
        """确认菜单是否打开；画面仍是首页时，再在菜单区域内重新点击。"""
        while True:
            start = time.monotonic()
            generation = self.control.resume_generation
            attempts = 0
            confirmed = 0
            home_frames = 0
            misses = 0
            next_with_nodes = False
            last_click = 0.0
            previous_home: np.ndarray | None = None
            retry_after = min(max(12.0, float(self.options.settle_seconds) + 5.0),
                              max(4.0, float(self.options.load_timeout) * 0.65))
            self.log(f"等待网易云侧边栏，每次尝试最长 {self.options.load_timeout} 秒。")
            while True:
                with_nodes = bool(self.node_reader and next_with_nodes)
                frame = self.observe(use_nodes=with_nodes)
                next_with_nodes = False
                if generation != self.control.resume_generation:
                    generation = self.control.resume_generation
                    start = time.monotonic()
                    attempts = 0
                    confirmed = 0
                    home_frames = 0
                    misses = 0
                    last_click = 0.0
                    previous_home = None
                if not self.is_loading(frame):
                    in_sidebar = self.is_sidebar(frame)
                    in_cloud = self.is_cloud(frame) or self.is_cloud_entry_popup(frame)
                    if in_sidebar or in_cloud:
                        misses = 0
                        next_with_nodes = with_nodes
                        confirmed += 1
                        if confirmed >= 2:
                            self.log("已确认网易云侧边栏打开。" if in_sidebar else "已检测到云贝页面。")
                            return frame
                    else:
                        confirmed = 0
                        if self.is_home(frame):
                            misses = 0
                            home_frames += 1
                            can_retry = (attempts < 3 and home_frames >= 2 and previous_home is not None
                                         and time.monotonic() - last_click >= retry_after
                                         and self._same_home_menu_area(previous_home, frame.image))
                            if attempts == 0 or can_retry:
                                match = self.vision.home_menu_button(frame)
                                if match:
                                    rect, theme, score = match
                                    source = f"识别到{theme}菜单图标（匹配度 {score:.2f}）"
                                else:
                                    rect = frame.region(0.045, 0.060, 0.088, 0.095)
                                    source = "使用首页菜单范围"
                                previous_home = frame.image.copy()
                                attempts += 1
                                self.tap(rect, f"{source}，尝试打开侧边栏（第 {attempts} 次）", report_coordinates=True)
                                last_click = self.device.last_input_at
                                start = last_click
                                home_frames = 0
                        else:
                            home_frames = 0
                            misses = 0 if with_nodes else misses + 1
                            next_with_nodes = bool(self.node_reader and misses >= 2)
                else:
                    confirmed = 0
                    home_frames = 0
                    misses = 0
                if time.monotonic() - start >= self.options.load_timeout and confirmed == 0:
                    break
                self.sleep(0.8)
            reviewed = self._review(lambda f: self.is_sidebar(f) or self.is_cloud(f) or self.is_cloud_entry_popup(f),
                                    "侧边栏或云贝页面", use_nodes=True, required_confirmations=2)
            if reviewed is not None:
                return reviewed
            self.pause(f"等待 {self.options.load_timeout} 秒后仍未确认侧边栏，已尝试点击 {attempts} 次。请检查首页菜单或手动打开后继续。")

    def cloud_from_home(self) -> None:
        while True:
            frame = self.wait_for(lambda f: self.page_kind(f) not in ("未知页面", "加载中"), "前往云贝中心的起始页面")
            kind = self.page_kind(frame)
            self.log(f"已确认当前页面：{kind}。")
            if kind == "云贝弹窗":
                self.wait_cloud_entry()
                self.check_chest()
                return
            if kind == "云贝中心":
                self.check_chest()
                return
            if kind in ("预约页面", "探索歌曲页面"):
                self.back_to_cloud()
                return
            if kind == "首页":
                self.log("从首页打开侧边栏。")
                frame = self.open_sidebar()
                if self.is_cloud(frame) or self.is_cloud_entry_popup(frame):
                    self.wait_cloud_entry()
                    self.check_chest()
                    return
                kind = "侧边栏" if self.is_sidebar(frame) else "未知页面"
            if kind == "侧边栏":
                frame = self.find_on_scrolling_page(lambda f: bool(f.find("我的云贝")), "侧边栏中的“我的云贝”", "侧边栏", guard=self.is_sidebar, toward_bottom_first=False)
                self.tap_hit(frame.find("我的云贝"), "点击侧边栏中的我的云贝")
                self.wait_cloud_entry()
                self.check_chest()
                return
            if kind in ("歌曲评分页面", "音乐合伙人任务中心", "音乐合伙人周小结"):
                self.back_to_home()
                continue
            if not self._review(lambda f: self.page_kind(f) in ("首页", "侧边栏", "云贝弹窗", "云贝中心",
                                                               "预约页面", "探索歌曲页面"),
                                "前往云贝中心的页面", required_confirmations=2):
                self.pause(f"当前为{kind}，请先处理当前页面并返回首页或云贝中心。")

    @staticmethod
    def _next_reward_video(frame: Frame) -> Hit | None:
        if frame.has("再看一个视频"):
            return frame.find("观看领奖励", area=(0.10, 0.20, 0.95, 0.85))
        return None

    def _reward_action(self, frame: Frame, context: str) -> RewardButton | None:
        # 先找卡片内的按钮。背景里的“已领取”和预约页的主按钮不能代替奖励。
        if context != "reservation":
            card = self.vision.reward_button(frame)
            if card:
                return card
        title = frame.find("恭喜", area=(0.05, 0.04, 0.95, 0.70))
        if not title or not frame.has("获得"):
            return None
        if context != "reservation":
            extra = frame.find("看广告额外领", "看视频额外领", area=(0.08, 0.18, 0.95, 0.85))
            if extra and extra.center[1] > title.center[1]:
                return RewardButton("extra", extra.rect)
        claim = frame.find("立即领取", area=(0.08, 0.20, 0.95, 0.80))
        if claim and claim.center[1] > title.center[1]:
            return RewardButton("claim", claim.rect)
        return None

    def wait_cloud_entry(self, *, after_ad: str = "",
                         packet_done: Callable[[Frame], bool] | None = None) -> Frame:
        warned = False
        sale_attempts = 0
        list_attempts = 0
        pet_attempts = 0
        generation = self.control.resume_generation
        clear_since = None

        def result(frame: Frame) -> bool:
            nonlocal clear_since
            if not after_ad:
                return self.cloud_ready(frame)
            if self._reward_action(frame, after_ad) or (after_ad == "packet" and self._next_reward_video(frame)):
                return True
            if frame.has("再看一个视频") or not self.cloud_ready(frame):
                clear_since = None
                return False
            if clear_since is None:
                clear_since = time.monotonic()
                self.log(f"已看到云贝中心，先观察 {REWARD_SETTLE_SECONDS:g} 秒，优先处理迟到的奖励弹窗。")
            if time.monotonic() - clear_since < REWARD_SETTLE_SECONDS:
                return False
            # 红包回调只判断是否已有可复核的行证据；不会用旁边的单个灰包作为领取回执。
            if packet_done is not None:
                return packet_done(frame)
            return not frame.has("开箱得云贝")

        def ready(frame: Frame) -> bool:
            nonlocal warned, sale_attempts, list_attempts, pet_attempts, generation, clear_since
            if generation != self.control.resume_generation:
                generation = self.control.resume_generation
                sale_attempts = 0
                list_attempts = 0
                pet_attempts = 0
                warned = False
            if result(frame):
                return True
            if not self.is_cloud_entry_popup(frame):
                return False
            clear_since = None
            if self.vision.reward_button(frame) or (self.vision.looks_like_reward_popup(frame)
                                                    and frame.has("VIP特权", "立即领取", "额外福利")):
                return False
            if self.is_flash_sale_list_popup(frame):
                sale_attempts = 0
                action = self.flash_sale_list_action(frame)
                close = self.vision.flash_sale_list_close_button(frame, action) if action else None
                if close and list_attempts < 2:
                    self.tap(close, "关闭0元秒杀奖品弹窗底部的关闭按钮")
                    list_attempts += 1
                elif not warned:
                    self.log("0元秒杀奖品弹窗仍在，等待识别领取按钮与其下方关闭按钮。")
                    warned = True
                return False
            list_attempts = 0
            if self.is_flash_sale_popup(frame):
                close = self.vision.flash_sale_close_button(frame)
                if close and sale_attempts < 2:
                    self.tap(close, "关闭超多好物0元秒杀弹窗右上角的关闭按钮")
                    sale_attempts += 1
                elif not warned:
                    self.log("0元秒杀弹窗仍在，等待关闭或页面加载完成。")
                    warned = True
                return False
            sale_attempts = 0
            if frame.has("听歌也能", "小动物啦"):
                close = self.vision.close_button(frame)
                if close and pet_attempts < 2:
                    self.tap(close, "关闭云贝中心弹窗")
                    pet_attempts += 1
                return False
            pet_attempts = 0
            return False

        description = "云贝中心"
        if after_ad:
            description = "红包奖励弹窗或可核实的红包进展（请核对领奖结果并返回红包行）" if packet_done else "宝箱奖励弹窗或开箱后的云贝中心"
        elif self.ad_stage == "claim_sent":
            description = "奖励弹窗消失并返回云贝中心"
        frame = self.wait_for(ready, description, review_predicate=result,
                              required_confirmations=1 if after_ad else 2,
                              interval=REVIEW_INTERVAL if after_ad else 0.8)
        if not after_ad:
            self.log("云贝中心已就绪。")
        return frame

    def back_to_cloud(self) -> None:
        while True:
            frame = self.wait_for(lambda f: self.page_kind(f) not in ("未知页面", "加载中"), "返回云贝中心的当前页面")
            kind = self.page_kind(frame)
            if kind == "云贝弹窗":
                self.wait_cloud_entry()
                self.check_chest()
                return
            if kind == "云贝中心":
                self.log("已确认返回云贝中心。")
                self.check_chest()
                return
            if kind in ("首页", "侧边栏"):
                self.cloud_from_home()
                return
            if kind in ("预约页面", "探索歌曲页面"):
                self.log(f"从{kind}执行安卓返回。")
                self.device.back()
                self.wait_for(lambda f: self.page_kind(f) in ("云贝中心", "云贝弹窗", "首页", "侧边栏"), "返回后的页面")
                continue
            if not self._review(lambda f: self.page_kind(f) in ("云贝中心", "云贝弹窗", "首页", "侧边栏"),
                                "返回云贝中心的页面", required_confirmations=2):
                self.pause(f"当前为{kind}，请处理当前页面并回到云贝中心后继续。")

    def find_cloud_row(self, *labels: str) -> tuple[Frame, Hit]:
        desc = "／".join(labels)
        frame = self.find_on_scrolling_page(lambda f: bool(f.find(*labels)), f"“{desc}”", "云贝中心", guard=self.cloud_ready)
        return frame, frame.find(*labels)

    def find_cloud_action(self, labels: tuple[str, ...], actions: tuple[str, ...]) -> tuple[Frame, Hit, Hit]:
        def match(frame: Frame) -> bool:
            row = frame.find(*labels)
            return bool(row and self.row_button(frame, row, *actions))
        frame = self.find_on_scrolling_page(match, f"“{'／'.join(labels)}”及其按钮", "云贝中心", guard=self.cloud_ready)
        row = frame.find(*labels)
        return frame, row, self.row_button(frame, row, *actions)

    def row_button(self, frame: Frame, row: Hit, *labels: str) -> Hit | None:
        cy = row.center[1]
        candidates = frame.find_all(*labels, area=(0.63, 0.10, 1.0, 0.98))
        tolerance = max(frame.h * 0.025, row.h * 1.2)
        candidates = [hit for hit in candidates if abs(hit.center[1] - cy) < tolerance]
        return min(candidates, key=lambda hit: abs(hit.center[1] - cy), default=None)

    def check_chest(self) -> None:
        if not self.options.chest or self.checking_chest:
            return
        if self.current_task and self.options.chest_timing == "after_task":
            if not self.chest_pending:
                self.log(f"宝箱检查安排在当前任务“{self.current_task}”完成后。")
            self.chest_pending = True
            return
        self.checking_chest = True
        try:
            while True:
                self.wait_cloud_entry()
                self.log("等待云贝中心宝箱状态加载。")
                start = time.monotonic()
                generation = self.control.resume_generation
                chest = None
                misses = 0
                next_with_nodes = False
                tried_nodes = False
                scan_window = min(8.0, max(4.0, self.options.load_timeout / 6.0))
                while True:
                    self.control.checkpoint()
                    if generation != self.control.resume_generation:
                        generation = self.control.resume_generation
                        start = time.monotonic()
                        misses = 0
                        next_with_nodes = False
                        tried_nodes = False
                    if time.monotonic() - start >= scan_window:
                        if not self.node_reader or tried_nodes:
                            break
                        next_with_nodes = True
                    with_nodes = bool(self.node_reader and next_with_nodes)
                    tried_nodes = tried_nodes or with_nodes
                    frame = self.observe(use_nodes=with_nodes)
                    next_with_nodes = False
                    if not self.cloud_ready(frame):
                        self.wait_cloud_entry()
                        start = time.monotonic()
                        misses = 0
                        tried_nodes = False
                        continue
                    chest = frame.find("开箱得云贝")
                    if chest:
                        break
                    misses = 0 if with_nodes else misses + 1
                    next_with_nodes = bool(self.node_reader and misses >= 2)
                    self.sleep(0.8)
                if not chest:
                    return
                self.tap_hit(chest, "发现可领取宝箱，开始开箱")
                if self.options.chest_video:
                    frame = self.wait_for(lambda f: f.has("恭喜") and f.has("开出")
                                          and bool(f.find("看视频再得", "看广告再得")), "宝箱弹窗及看视频按钮")
                    hit = frame.find("看视频再得", "看广告再得")
                    self.tap_hit(hit, "宝箱：选择看视频领取")
                    self.ad_sequence("chest", "宝箱奖励广告页面")
                else:
                    frame = self.wait_for(lambda f: f.has("恭喜") and f.has("开出") and bool(f.find("直接领取")), "宝箱弹窗及直接领取按钮")
                    hit = frame.find("直接领取")
                    amount = self.vision.reward_amount(frame, hit.rect)
                    self.summary.mark_work()
                    self.tap_hit(hit, "宝箱：直接领取")
                    self.wait_cloud_entry()
                    self.summary.add_reward(amount)
                self.sleep(1.5)
        finally:
            self.checking_chest = False

    def _video_countdown(self, frame: Frame, *, refine: bool = False, ad_only: bool = False) -> int | None:
        """只把广告页顶部的“看 N 秒广告/视频”当作剩余倒计时。"""
        hits = [h for h in frame.hits if h.center[1] <= frame.h * 0.25
                and (not ad_only or h.center[0] <= frame.w * 0.70)]
        text = compact(" ".join(h.text for h in sorted(hits, key=lambda h: (h.y, h.x))))
        text = text.replace("０", "0").replace("o", "0")
        pattern = r"(?:观看|看)(?<!\d)(\d{1,3})(?:秒|s)" + (r"广告" if ad_only else r"(?:广告|视频)")
        match = re.search(pattern, text)
        if match is None and refine:
            crop = frame.image[:max(1, int(frame.h * 0.25)), :max(1, int(frame.w * (0.70 if ad_only else 1.0)))]
            enlarged = cv2.resize(crop, None, fx=1.5, fy=1.5, interpolation=cv2.INTER_CUBIC)
            hits = self.vision._read_text(enlarged)
            text = compact(" ".join(h.text for h in sorted(hits, key=lambda h: (h.y, h.x))))
            text = text.replace("０", "0").replace("o", "0")
            match = re.search(pattern, text)
        return int(match.group(1)) if match else None

    def remember_ad_timer(self, frame: Frame) -> None:
        self.ad_wait_reference = frame.image.copy()
        top_hits = [hit for hit in frame.hits if hit.center[1] <= frame.h * 0.25
                    and hit.center[0] <= frame.w * 0.75]
        candidates = [hit for hit in top_hits if re.search(r"\d{1,3}\s*(?:秒|s)", compact(hit.text))]
        if not candidates:
            candidates = [hit for hit in top_hits if "秒" in hit.text]
        if candidates:
            hit = min(candidates, key=lambda item: (item.y, item.x))
            self.ad_timer_area = (max(0.0, (hit.x - frame.w * 0.02) / frame.w),
                                  max(0.0, (hit.y - frame.h * 0.01) / frame.h),
                                  min(1.0, (hit.x + hit.w + frame.w * 0.02) / frame.w),
                                  min(1.0, (hit.y + hit.h + frame.h * 0.01) / frame.h))
        else:
            self.ad_timer_area = None

    def confirm_ad_seconds(self, frame: Frame, seconds: int, *, direct: bool, landing: bool = False) -> int:
        """只重读顶部计时区域，明显跳变时采用较长的已识别时间。"""
        if self.ad_wait_reference is None or self._video_countdown(frame, ad_only=direct) is not None or landing:
            self.remember_ad_timer(frame)
        self.ad_wait_seconds = seconds
        if seconds <= 1:
            return seconds
        started = time.monotonic()
        self.sleep(0.8)
        right = 0.75 if direct else 1.0
        top = self.observe(use_nodes=False, settle_seconds=0, region=(0.0, 0.0, right, 0.25))
        repeated = self._seconds(top) if landing else self._video_countdown(top, refine=True, ad_only=direct)
        if repeated is None:
            self.log(f"广告计时复核暂未读到数字，先按已识别的 {seconds} 秒等待。")
            return seconds
        elapsed = time.monotonic() - started
        if repeated > seconds + 1 or seconds - repeated > elapsed + 2:
            chosen = max(seconds, repeated)
            self.log(f"广告计时两次识别为 {seconds}、{repeated} 秒，按较长的 {chosen} 秒等待并继续复核。")
            return chosen
        return repeated

    def ad_timer_disappeared(self, image: np.ndarray) -> bool:
        if self.ad_wait_reference is None or self.ad_timer_area is None:
            return False
        before = self.ad_wait_reference
        if before.shape != image.shape:
            return False
        h, w = image.shape[:2]
        x1, y1, x2, y2 = (int(self.ad_timer_area[0] * w), int(self.ad_timer_area[1] * h),
                          int(self.ad_timer_area[2] * w), int(self.ad_timer_area[3] * h))
        old = cv2.cvtColor(before[y1:y2, x1:x2], cv2.COLOR_BGR2GRAY)
        new = cv2.cvtColor(image[y1:y2, x1:x2], cv2.COLOR_BGR2GRAY)
        old_edges = cv2.Canny(old, 60, 150)
        new_edges = cv2.Canny(new, 60, 150)
        old_count = int(np.count_nonzero(old_edges))
        new_count = int(np.count_nonzero(new_edges))
        changed = float(np.mean(cv2.absdiff(old, new)))
        return old_count > 10 and new_count < old_count * 0.55 and changed > 2.0

    def _direct_video_surface(self, frame: Frame) -> bool:
        """倒计时消失后，用页面下方的广告信息确认仍停留在原广告页。"""
        entry = frame.find("进入落地页查看详情", "进入落地页", area=(0.05, 0.45, 0.95, 1.0))
        if not entry:
            return False
        hits = [h for h in frame.hits if h.center[1] >= frame.h * 0.45]
        text = compact(" ".join(h.text for h in sorted(hits, key=lambda h: (h.y, h.x))))
        return "立即获取权益" in text or bool(re.search(r"(?:观看|看)\d{1,3}(?:秒|s)视频", text))

    def _same_direct_ad(self, frame: Frame) -> bool:
        """用广告下方的静态区域辅助确认仍在同一直接观看页。"""
        reference = self.ad_wait_reference
        if (not self.ad_direct or reference is None or reference.shape != frame.image.shape
                or self.is_loading(frame) or self.is_cloud(frame) or self.is_home(frame)
                or self.is_reservation(frame) or self.popup_visible(frame)):
            return False
        h, w = frame.image.shape[:2]
        old = reference[int(h * 0.55):int(h * 0.94), int(w * 0.04):int(w * 0.96)]
        new = frame.image[int(h * 0.55):int(h * 0.94), int(w * 0.04):int(w * 0.96)]
        old = cv2.resize(old, (96, 96), interpolation=cv2.INTER_AREA)
        new = cv2.resize(new, (96, 96), interpolation=cv2.INTER_AREA)
        return float(np.mean(cv2.absdiff(old, new))) < 8.0

    def _continue_watching(self, frame: Frame) -> tuple[Hit, int | None] | None:
        """广告未看完时的挽留弹窗：继续观看 + 离开/换一个。"""
        button = frame.find("继续观看", area=(0.05, 0.25, 0.95, 0.86))
        leave = frame.find("狠心离开", "换一个", area=(0.05, 0.45, 0.95, 0.90))
        if not button or not leave:
            return None
        hits = [h for h in frame.hits if frame.h * 0.20 <= h.center[1] <= frame.h * 0.78]
        text = compact(" ".join(h.text for h in sorted(hits, key=lambda h: (h.y, h.x))))
        text = text.replace("０", "0").replace("o", "0")
        match = re.search(r"(?:观看|看)(?<!\d)(\d{1,3})(?:秒|s)(?:视频|广告)", text)
        return button, int(match.group(1)) if match else None

    @staticmethod
    def _video_reward_ready(frame: Frame) -> bool:
        return frame.has("观看完成", "观看完毕", "播放完成", "已获得奖励", "已获得权益",
                         "奖励已发放", "奖励已到账", "奖励已领取", "权益已到账", "广告已结束",
                         "可领取奖励", "可领取权益", "奖励已解锁", "奖励领取成功")

    def _seconds(self, frame: Frame) -> int | None:
        direct_remaining = self._video_countdown(frame, ad_only=True)
        if direct_remaining is not None:
            return direct_remaining
        landing = frame.has("点击后停留", "点击跳转", "进入落地页", "落地页查看")
        if landing:
            # 落地页的停留要求和广告视频剩余秒数可能同时显示。
            for hit in frame.hits:
                value = compact(hit.text).replace("０", "0").replace("o", "0")
                match = re.search(r"(?:停留|浏览|点击).{0,10}?(\d{1,3})(?:秒|s)", value)
                if match:
                    return int(match.group(1))
            for area in ((0.0, 0.0, 1.0, 0.25), (0.0, 0.48, 1.0, 1.0)):
                hits = [h for h in frame.hits if area[0] * frame.w <= h.center[0] <= area[2] * frame.w and area[1] * frame.h <= h.center[1] <= area[3] * frame.h]
                value = compact(" ".join(h.text for h in sorted(hits, key=lambda h: (h.y, h.x))))
                match = re.search(r"(?:停留|浏览|点击).{0,10}?(\d{1,3})(?:秒|s)", value)
                if match:
                    return int(match.group(1))
            return None
        else:
            remaining = self._video_countdown(frame)
            if remaining is not None:
                return remaining
        for hit in frame.hits:
            value = compact(hit.text).replace("０", "0").replace("Ｏ", "0").replace("o", "0")
            match = re.search(r"(\d{1,3})\s*(?:秒|s)", value)
            if match and any(word in value for word in ("停留", "观看", "浏览", "点击", "领取", "奖励", "秒后")):
                return int(match.group(1))
        for area in ((0.0, 0.0, 1.0, 0.25), (0.0, 0.48, 1.0, 1.0)):
            hits = [h for h in frame.hits if area[0] * frame.w <= h.center[0] <= area[2] * frame.w and area[1] * frame.h <= h.center[1] <= area[3] * frame.h]
            value = compact(" ".join(h.text for h in sorted(hits, key=lambda h: (h.y, h.x))))
            match = re.search(r"(?:停留|观看|浏览|点击).{0,10}?(\d{1,3})(?:秒|s)", value)
            if match:
                return int(match.group(1))
        return None

    def _advert_page(self, frame: Frame) -> bool:
        return bool(self._continue_watching(frame) or self._video_countdown(frame) is not None
                    or self._direct_video_surface(frame)
                    or (frame.has("点击后停留", "点击跳转", "进入落地页查看详情", "当前页停留", "当前页面停留", "观看视频", "秒后领取")
                        and self._seconds(frame) is not None))

    def wait_ad_entry(self, description: str) -> Frame:
        """常见广告先识别顶部提示，未命中时扩大到整屏识别。"""
        started = time.monotonic()
        self.log(f"广告阶段：等待{description}，最长 {self.options.load_timeout} 秒。")
        top = self.observe(use_nodes=False, region=(0.0, 0.0, 1.0, 0.25))
        direct = self._video_countdown(top, ad_only=True)
        if not self.is_loading(top) and (self._video_countdown(top) is not None
                or (top.has("点击后停留", "当前页停留", "当前页面停留") and self._seconds(top) is not None)):
            if direct is not None:
                self.ad_direct = True
                self.ad_kind = "直接观看"
                self.ad_wait_seconds = direct
                self.remember_ad_timer(top)
            self.log("已通过顶部计时提示确认广告页面。")
            return top
        remaining = max(0.5, self.options.load_timeout - (time.monotonic() - started))
        return self.wait_for(self._advert_page, description, timeout=remaining)

    def _landing_action(self, frame: Frame) -> Hit | None:
        return frame.find("进入落地页查看详情", "进入落地页", "查看详情",
                          "跳转详情页或第三方应用", "跳转详情页", "跳转第三方应用",
                          area=(0.04, 0.35, 0.98, 0.99))

    def _ad_download_action(self, frame: Frame) -> Hit | None:
        action = frame.find("立即下载", "下载安装", "立即安装", area=(0.08, 0.22, 0.92, 0.85))
        if not action or not frame.has("应用权限", "隐私政策", "开发者", "版本号", "更新时间"):
            return None
        return action

    def _ad_download_close(self, frame: Frame) -> tuple[int, int, int, int] | None:
        action = self._ad_download_action(frame)
        if action:
            close = self.vision.flash_sale_list_close_button(frame, action, below=0.36)
            if close:
                return close
        if frame.has("应用权限", "隐私政策", "开发者", "版本号", "更新时间"):
            return self.vision.ad_end_card_close(frame.image)
        return None

    def _page_changed(self, before: np.ndarray, after: np.ndarray) -> bool:
        small_a = cv2.resize(before, (96, 160))
        small_b = cv2.resize(after, (96, 160))
        return float(np.mean(cv2.absdiff(small_a, small_b))) > 14.0

    def _landing_screenshot(self) -> np.ndarray:
        """落地页只取画面判断跳转和返回，避免识别正文或输入信息。"""
        while True:
            self.control.checkpoint()
            self.check_ad_resume()
            self.last_frame = None
            try:
                image = self.device.screenshot()
                self.last_image = image
                self.check_ad_resume()
                return image
            except (MuMuError, OSError) as exc:
                self.pause(f"落地页截图失败：{exc}\n请处理后点击继续。")

    def _wait_landing_open(self, before: np.ndarray) -> np.ndarray:
        start = time.monotonic()
        generation = self.control.resume_generation
        review_until = None
        changed = 0
        previous = None
        self.log(f"等待广告落地页打开，最长 {self.options.load_timeout} 秒。")
        while True:
            image = self._landing_screenshot()
            if generation != self.control.resume_generation:
                generation = self.control.resume_generation
                start = time.monotonic()
                changed = 0
                previous = None
            height = image.shape[0]
            content = image[int(height * 0.18):int(height * 0.90)]
            content = cv2.resize(content, (96, 128), interpolation=cv2.INTER_AREA)
            has_content = float(np.std(cv2.cvtColor(content, cv2.COLOR_BGR2GRAY))) >= 5.0
            opened = self._page_changed(before, image) and has_content
            stable = previous is None or not self._page_changed(previous, image)
            changed = (changed + 1 if stable else 1) if opened else 0
            previous = image
            if changed >= 2:
                header = self.recognize_frame(image, region=(0.0, 0.0, 1.0, 0.15))
                self.check_ad_resume()
                arrow = self.vision.landing_back_button(image)
                if self.is_loading(header):
                    changed = 0
                elif arrow or changed >= 3:
                    self.log("广告阶段：落地页画面已进入并稳定，开始停留计时。")
                    return image
            if review_until is None and time.monotonic() - start >= self.options.load_timeout:
                review_until = self._review_deadline("落地页打开") or 0
            if review_until is not None and time.monotonic() >= review_until:
                self.pause("等待后仍未确认进入广告落地页，请检查模拟器画面后继续。")
                start = time.monotonic()
                review_until = None
                changed = 0
                previous = None
            self.sleep(0.8)

    def _wait_landing_exit(self, before: np.ndarray, advert: np.ndarray, had_arrow: bool,
                           limit: float) -> tuple[bool, np.ndarray]:
        start = time.monotonic()
        generation = self.control.resume_generation
        confirmed = 0
        while True:
            image = self._landing_screenshot()
            if generation != self.control.resume_generation:
                generation = self.control.resume_generation
                start = time.monotonic()
                confirmed = 0
            ad_again = not self._page_changed(advert, image)
            arrow_gone = not had_arrow or self.vision.landing_back_button(image) is None
            changed = self._page_changed(before, image)
            arrived = ad_again
            if not arrived and changed and arrow_gone:
                header = self.recognize_frame(image, region=(0.0, 0.0, 1.0, 0.18))
                self.check_ad_resume()
                arrived = (self._video_countdown(header) is not None
                           or header.has("云贝中心", "预约领云贝", "点击后停留", "观看完成", "广告已结束", "广告")
                           or self.vision.looks_like_ad_end_card(image)
                           or self.vision.looks_like_reward_popup(Frame(image, [])))
                if not arrived:
                    footer = self.recognize_frame(image, region=(0.0, 0.90, 1.0, 1.0))
                    self.check_ad_resume()
                    arrived = bool(footer.find("首页") and footer.find("搜索", "关注"))
            confirmed = confirmed + 1 if arrived else 0
            if confirmed >= 2:
                return True, image
            if time.monotonic() - start >= limit:
                return False, image
            self.sleep(0.8)

    def _return_from_landing(self, current: np.ndarray, advert: np.ndarray) -> bool:
        """返回值表示是否经过手动处理。"""
        arrow = self.vision.landing_back_button(current)
        if arrow:
            self.tap(arrow, "点击落地页左上角返回箭头")
        else:
            self.check_ad_resume()
            self.device.back()
            self.check_ad_resume()
            self.log("未识别到落地页箭头，使用安卓返回。")
        probe = min(float(self.options.load_timeout), max(5.0, self.options.settle_seconds + 1.0))
        exited, latest = self._wait_landing_exit(current, advert, bool(arrow), probe)
        if exited:
            self.log("已确认退出落地页。")
            return False
        self.log("落地页尚未退出，尝试另一种返回方式。")
        fallback_arrow = self.vision.landing_back_button(latest) if not arrow else None
        if fallback_arrow:
            self.tap(fallback_arrow, "点击落地页左上角返回箭头")
        else:
            self.check_ad_resume()
            self.device.back()
            self.check_ad_resume()
            self.log("尝试安卓返回。")
        exited, _ = self._wait_landing_exit(latest, advert, bool(arrow or fallback_arrow), float(self.options.load_timeout))
        if not exited and self.options.review_seconds:
            self.log(f"警告：落地页返回状态暂未确认，自动复核 {self.options.review_seconds} 秒。")
            exited, _ = self._wait_landing_exit(latest, advert, bool(arrow or fallback_arrow),
                                                self.options.review_seconds)
        if exited:
            self.log("已确认退出落地页。")
            return False
        self.pause("广告落地页已等待结束，但尚未确认返回。请手动返回广告或奖励页面后继续。")
        return True

    def _ad_returned(self, frame: Frame) -> bool:
        return bool(self.is_cloud(frame) or self.is_reservation(frame) or self.is_cloud_entry_popup(frame)
                    or self.vision.reward_button(frame)
                    or (frame.has("恭喜") and frame.has("获得") and frame.has("云贝"))
                    or (self.vision.looks_like_reward_popup(frame) and frame.has("云贝", "VIP特权")))

    def close_ad_top(self, frame: Frame, description: str) -> None:
        def button(f: Frame):
            if f.node_ad_close:
                return f.node_ad_close, "控件"
            close = self.vision.ad_top_close_button(f)
            if close:
                return close, "叉号"
            label = f.find("关闭", "跳过", area=(0.78, 0.01, 1.0, 0.22))
            return (label.rect, "文字") if label else None

        if self._ad_returned(frame):
            return
        target = button(frame)
        if not target:
            frame = self._review(lambda f: self._ad_returned(f) or button(f), "广告关闭按钮或返回页面", use_nodes=True)
            if frame is None:
                self.pause("广告已等待结束，但右上角关闭按钮尚未识别。请手动处理后点击继续。")
                return
            if self._ad_returned(frame):
                return
            target = button(frame)
        rect, source = target
        self.tap(rect, f"{description}（{source}定位）")

    def _wait_video_remaining(self, remaining: int, *, reference: Frame | None = None) -> Frame | None:
        """等待视频剩余时间，再复查倒计时和挽留弹窗。"""
        if reference is not None and (self.ad_wait_reference is None or self._video_countdown(reference) is not None):
            self.remember_ad_timer(reference)
        checks = 0
        while True:
            self.ad_stage = "video_wait"
            self.ad_wait_seconds = remaining
            self.ad_wait_complete = False
            extra = random.uniform(3.0, 6.0)
            self.log(f"广告阶段：视频等待；剩余 {remaining} 秒，额外等待 {extra:.1f} 秒。")
            self.sleep(remaining + extra)
            self.ad_wait_complete = True
            frame = self.observe(use_nodes=False)
            if self._continue_watching(frame):
                self.ad_stage = "ad"
                return None
            if (self._video_reward_ready(frame) or self.vision.reward_button(frame) is not None
                    or self.cloud_ready(frame) or self.is_reservation(frame)):
                self.ad_stage = "ad"
                return frame
            value = self._video_countdown(frame, refine=True)
            if value is None or value == 0:
                # 只重读顶部，动态广告正文不会强制再次做整屏 OCR。
                first_value = value
                self.sleep(0.8)
                top = self.observe(use_nodes=False, settle_seconds=0, region=(0.0, 0.0, 1.0, 0.25))
                value = self._video_countdown(top, refine=True)
                if first_value is None and value == 0:
                    self.sleep(0.8)
                    top = self.observe(use_nodes=False, settle_seconds=0, region=(0.0, 0.0, 1.0, 0.25))
                    value = self._video_countdown(top, refine=True)
                if self._page_changed(frame.image, top.image):
                    frame = self.recognize_frame(top.image)
                    self.last_frame = frame
                    self.check_ad_resume()
                    if self._continue_watching(frame):
                        self.ad_stage = "ad"
                        return None
                    if (self._video_reward_ready(frame) or self.vision.reward_button(frame) is not None
                            or self.cloud_ready(frame) or self.is_reservation(frame)):
                        self.ad_stage = "ad"
                        return frame
                if value is None and not self.ad_timer_disappeared(top.image):
                    reviewed = self._review(lambda f: self._continue_watching(f) or self._ad_returned(f)
                                            or self._video_reward_ready(f) or self._video_countdown(f) is not None
                                            or self.ad_timer_disappeared(f.image), "视频计时状态")
                    if reviewed is None:
                        self.pause("广告等待已结束，但顶部计时状态尚未确认。请确认后手动关闭广告，再点击继续。")
                    else:
                        frame = reviewed
                        if self._continue_watching(frame):
                            self.ad_stage = "ad"
                            return None
                        value = 0 if self._ad_returned(frame) else self._video_countdown(frame, refine=True)
            if value is None or value == 0:
                self.log("广告计时已结束或原倒计时区域已消失，继续确认后续页面。")
                self.ad_stage = "ad"
                return frame
            remaining = value
            checks += 1
            if checks >= 3:
                self.pause("广告视频倒计时仍未结束，请检查广告播放状态后继续。")
                checks = 0

    def handle_one_ad(self, frame: Frame, direct_remaining: int | None) -> tuple[bool, bool]:
        if direct_remaining is not None and frame.find("点击后停留", area=(0.0, 0.0, 0.75, 0.25)):
            self.pause("广告同时显示直接观看和点击后停留的要求，请确认并处理后继续。")
            return False, True
        if direct_remaining is not None:
            self.ad_kind = "直接观看"
            self.ad_direct = True
            self.ad_stage = "video_wait"
            self.log(f"广告类型：直接观看；顶部显示 {direct_remaining} 秒。")
            direct_remaining = self.confirm_ad_seconds(frame, direct_remaining, direct=True)
            current = self._wait_video_remaining(direct_remaining, reference=frame)
            return current is not None, False
        if self._direct_video_surface(frame) and not frame.has("点击后停留", "点击跳转"):
            self.pause("广告顶部倒计时未识别，请确认广告时间和当前页面后继续。")
            return False, True
        seconds = self._seconds(frame)
        if seconds is None:
            self.pause("广告等待时间未识别，请手动处理广告后继续。")
            return False, True
        landing = frame.has("点击后停留", "点击跳转", "进入落地页", "落地页查看")
        if frame.find("点击后停留", "当前页停留", "当前页面停留", area=(0.0, 0.0, 1.0, 0.25)):
            seconds = self.confirm_ad_seconds(frame, seconds, direct=False, landing=True)
        extra = random.uniform(3.0, 6.0)
        if landing:
            self.ad_kind = "点击后停留"
            self.log(f"广告类型：点击后停留；页面要求 {seconds} 秒。")
            hit = self._landing_action(frame)
            if not hit:
                frame = self.find_on_scrolling_page(
                    lambda f: bool(self._landing_action(f)),
                    "广告落地页入口", "当前广告页",
                    guard=lambda f: not self.is_cloud(f) and not self.is_home(f)
                    and not f.has("了解更多", "恭喜", "观看领奖励")
                    and f.has("点击后停留", "点击跳转", "停留", "广告"),
                )
                hit = self._landing_action(frame)
            original = frame.image.copy()
            self.ad_stage = "landing_open"
            self.ad_landing_before = original
            self.ad_landing_opened = None
            self.ad_landing_seconds = seconds
            self.ad_wait_seconds = seconds
            self.ad_wait_complete = False
            self.tap_hit(hit, f"广告：进入落地页，要求停留 {seconds} 秒")
            opened = self._wait_landing_open(original)
            self.ad_landing_opened = opened.copy()
            self.ad_stage = "landing_wait"
            opened_arrow = self.vision.landing_back_button(opened)
            self.log(f"落地页等待 {seconds} 秒，额外等待 {extra:.1f} 秒。")
            self.sleep(seconds + extra)
            self.check_ad_resume()
            self.ad_wait_complete = True
            self.ad_stage = "landing_return"
            current = self._landing_screenshot()
            already_returned = not self._page_changed(original, current)
            if opened_arrow and self.vision.landing_back_button(current) is None and self._page_changed(opened, current):
                already_returned = True
            if already_returned:
                self.log("落地页状态已变化，继续识别广告或奖励页面。")
                self.ad_stage = "ad"
                return True, True
            manual_recovery = self._return_from_landing(current, original)
            self.ad_stage = "ad"
            return True, manual_recovery
        else:
            self.ad_kind = "当前页停留"
            self.ad_stage = "video_wait"
            self.ad_wait_seconds = seconds
            self.ad_wait_complete = False
            self.remember_ad_timer(frame)
            self.log(f"广告类型：当前页停留；要求 {seconds} 秒，额外等待 {extra:.1f} 秒。")
            self.sleep(seconds + extra)
            self.ad_wait_complete = True
            current = self.observe()
            if self._continue_watching(current):
                self.log("广告仍有剩余时间，先处理继续观看弹窗。")
                return False, False
            remaining = self._video_countdown(current, refine=True)
            if remaining is not None and remaining > 0:
                current = self._wait_video_remaining(remaining, reference=current)
                if current is None:
                    return False, False
            if self._continue_watching(current):
                return False, False
            if self._advert_page(current) or self._video_reward_ready(current):
                self.close_ad_top(current, "关闭已等待的广告")
            else:
                self.log("广告等待结束后页面已变化，继续识别当前页面。")
            self.ad_stage = "ad"
        return True, False

    def close_popup(self, frame: Frame, reason: str) -> bool:
        start = time.monotonic()
        generation = self.control.resume_generation
        def close_button(f: Frame):
            if self.is_loading(f):
                return None
            close = self.vision.ad_end_card_close(f.image) if self.ad_generation is not None else None
            return close or self.vision.close_button(f)

        def finished(f: Frame) -> bool:
            return self.ad_generation is not None and self._ad_returned(f)

        while True:
            self.control.checkpoint()
            if generation != self.control.resume_generation:
                generation = self.control.resume_generation
                start = time.monotonic()
            if finished(frame):
                return True
            close = close_button(frame)
            if not close and time.monotonic() - start >= self.options.load_timeout:
                frame = self._review(lambda f: finished(f) or close_button(f), "弹窗关闭按钮")
                if frame is None:
                    break
                if finished(frame):
                    return True
                close = close_button(frame)
            if close:
                self.tap(close, reason)
                if frame.has("了解更多"):
                    self.wait_for(lambda f: finished(f) or not f.has("了解更多"), "广告结束弹窗关闭")
                return True
            self.sleep(0.8)
            frame = self.observe()
        self.pause(f"{reason}：未识别到关闭按钮，请手动关闭后继续。")
        return False

    def open_extra_reward_ad(self, frame: Frame) -> None:
        def extra_visible(current: Frame) -> bool:
            card = self.vision.reward_button(current)
            return bool(card and card.state == "extra"
                        and current.find("看广告额外领", "看视频额外领", area=(0.08, 0.18, 0.95, 0.85)))

        for attempt in range(2):
            card = self.vision.reward_button(frame)
            extra = frame.find("看广告额外领", "看视频额外领", area=(0.08, 0.18, 0.95, 0.85))
            if not (card and card.state == "extra" and extra):
                break
            self.tap(card.rect, f"观看额外奖励广告（第 {attempt + 1} 次）")
            frame = self.wait_for(lambda f: self._advert_page(f) or extra_visible(f), "额外奖励广告或原奖励弹窗")
            if self._advert_page(frame):
                return
            self.log("奖励按钮仍在，重新确认后再试。")
        self.pause("额外奖励广告未能打开。请手动完成广告和领取，返回任务页面后点击继续。")
        raise RetryTask()

    def _recover_ad_state(self, context: str) -> tuple[bool, bool]:
        """继续时从当前画面恢复；落地页只检查页头和画面，不识别正文。"""
        loading_since = time.monotonic()
        finished_landing = False
        while True:
            if self.ad_stage.startswith("landing"):
                image = self._landing_screenshot()
                header = self.recognize_frame(image, region=(0.0, 0.0, 1.0, 0.18))
                footer = self.recognize_frame(image, region=(0.0, 0.90, 1.0, 1.0))
                normal_page = (header.has("云贝中心", "预约领云贝", "点击后停留", "继续观看")
                               or self._video_countdown(header) is not None
                               or bool(footer.find("首页") and footer.find("搜索", "关注"))
                               or self.vision.looks_like_ad_end_card(image))
                saved = self.ad_landing_opened
                same_landing = bool(saved is not None and not self._page_changed(saved, image))
                arrow = self.vision.landing_back_button(image)
                if saved is not None and arrow and not same_landing:
                    height = image.shape[0]
                    before_header = cv2.resize(saved[:int(height * 0.15)], (120, 36))
                    after_header = cv2.resize(image[:int(height * 0.15)], (120, 36))
                    same_landing = float(np.mean(cv2.absdiff(before_header, after_header))) < 8.0
                if (saved is None and self.ad_stage == "landing_open" and arrow and header.hits
                        and self.ad_landing_before is not None
                        and self._page_changed(self.ad_landing_before, image)):
                    same_landing = True
                if not normal_page and same_landing and self.ad_landing_before is not None:
                    if self.ad_stage != "landing_return":
                        seconds = self.ad_landing_seconds
                        if seconds is None:
                            self.pause("无法确认落地页的停留时间，请处理后返回广告页或云贝中心，再点击继续。")
                            continue
                        extra = random.uniform(3.0, 6.0)
                        self.log(f"继续后仍在落地页，重新等待 {seconds} 秒，额外等待 {extra:.1f} 秒。")
                        self.sleep(seconds + extra)
                        self.check_ad_resume()
                        self.ad_stage = "landing_return"
                        image = self._landing_screenshot()
                    self._return_from_landing(image, self.ad_landing_before)
                    self.check_ad_resume()
                    self.record_ad_wait()
                    self.ad_stage = "ad"
                    return True, False
                if not normal_page:
                    self.pause("继续后暂未确认当前页面，请返回广告页、奖励页面或云贝中心后继续。")
                    continue
                frame = self.recognize_frame(image)
                self.last_frame = frame
                self.check_ad_resume()
                if self.ad_stage == "landing_return":
                    self.record_ad_wait()
                    finished_landing = True
                self.ad_stage = "ad"
            else:
                frame = self.observe(use_nodes=False, settle_seconds=0)

            if self.is_loading(frame) or not frame.hits:
                if time.monotonic() - loading_since >= self.options.load_timeout:
                    self.pause("继续后页面仍未加载完成，请检查当前画面后继续。")
                self.sleep(0.8)
                continue
            card = self.vision.reward_button(frame)
            claim = frame.find("立即领取", area=(0.08, 0.20, 0.95, 0.80))
            extra = frame.find("看广告额外领", "看视频额外领", area=(0.08, 0.18, 0.95, 0.85))
            if ((card is not None and card.state in ("claim", "extra"))
                    or (frame.has("恭喜") and frame.has("获得") and (claim or extra))
                    or self._ad_download_close(frame)
                    or frame.has("再看一个视频")):
                self.log("继续后识别到广告结束页或奖励弹窗，按当前画面处理。")
                return True, self.ad_direct
            if self.is_cloud_entry_popup(frame) or self.cloud_ready(frame) or self.is_reservation(frame) or self.is_sidebar(frame) or self.is_home(frame):
                self.log("继续后已回到任务页面，重新检查当前任务的实际状态。")
                raise RetryTask()
            if (self.ad_kind == "当前页停留" and self.ad_wait_complete and self.ad_wait_reference is not None
                    and not self._page_changed(self.ad_wait_reference, frame.image)
                    and not self._continue_watching(frame) and self._advert_page(frame)):
                self.log("继续后仍在原广告页，恢复等待后的关闭步骤。")
                self.record_ad_wait()
                self.ad_stage = "ad"
                return True, False
            if (self.ad_direct and self.ad_wait_seconds is not None and not self._continue_watching(frame)
                    and (self._direct_video_surface(frame) or self._same_direct_ad(frame))
                    and self._video_countdown(frame, refine=True, ad_only=True) is None):
                if self.ad_wait_complete and self.ad_timer_disappeared(frame.image):
                    self.log("继续后确认原倒计时区域已消失，恢复广告结束处理。")
                    self.record_ad_wait()
                    self.ad_stage = "ad"
                    return True, True
                self.log(f"继续后仍在广告页，按此前识别的 {self.ad_wait_seconds} 秒重新等待并复核。")
                completed = self._wait_video_remaining(self.ad_wait_seconds, reference=frame)
                if completed is not None:
                    self.record_ad_wait()
                    return True, True
                return False, True
            if (self._continue_watching(frame) or self._video_countdown(frame, ad_only=True) is not None
                    or frame.find("点击后停留", area=(0.0, 0.0, 0.75, 0.25))):
                self.log("继续后识别到广告页，重新判断广告类型和等待时间。")
                return finished_landing, self.ad_direct if finished_landing else False
            if frame.has("了解更多") and not self._direct_video_surface(frame):
                self.log("继续后识别到广告结束页，按当前画面处理。")
                return True, self.ad_direct
            if self._advert_page(frame):
                self.log("继续后识别到广告页，重新判断广告类型和等待时间。")
                return finished_landing, self.ad_direct if finished_landing else False
            if self._video_reward_ready(frame):
                return True, self.ad_direct
            kind = self.page_kind(frame)
            if kind in ("云贝中心", "云贝弹窗", "预约页面", "首页", "侧边栏"):
                self.log(f"继续后已回到{kind}，重新检查当前任务的实际状态。")
                raise RetryTask()
            self.pause("继续后暂未确认当前页面，请返回广告页、奖励页面或云贝中心后继续。")

    def _after_claim(self, context: str) -> Frame:
        if context == "reservation":
            return self.wait_for(self.is_reservation, "领取奖励后的预约页面")
        return self.wait_cloud_entry()

    def ad_sequence(self, context: str, description: str, *,
                    packet_done: Callable[[Frame], bool] | None = None) -> tuple[bool, Frame]:
        """从广告入口到领取都在同一个恢复范围内。"""
        self.ad_generation = self.control.resume_generation
        self.ad_stage = "opening"
        self.ad_landing_before = None
        self.ad_landing_opened = None
        self.ad_landing_seconds = None
        self.reset_ad_wait()
        opening = True
        recovering = False
        handled = False
        direct = False
        names = {"packet": "视频红包", "chest": "宝箱", "reservation": "预约云贝"}
        self.log(f"广告阶段：{names.get(context, context)}开始，等待广告页面。")
        try:
            while True:
                try:
                    if self.ad_stage == "claim_sent":
                        # 人工介入后无法区分自动领取和手动领取，只核对任务页面。
                        return False, self._after_claim(context)
                    if recovering:
                        handled, direct = self._recover_ad_state(context)
                        opening = False
                        recovering = False
                    if opening:
                        self.wait_ad_entry(description)
                        self.ad_stage = "ad"
                        opening = False
                    result = self._ad_sequence(context, handled_ad=handled, direct_watch=direct,
                                               packet_done=packet_done)
                    self.check_ad_resume()
                    return result
                except AdResumed:
                    self.ad_generation = self.control.resume_generation
                    if self.ad_stage == "claim_sent":
                        self.log("领取请求已发出，继续后只检查任务页面。")
                        continue
                    recovering = True
                    self.log("继续后重新识别当前页面，不沿用暂停前的广告步骤。")
        finally:
            self.ad_generation = None
            self.ad_stage = ""
            self.ad_landing_before = None
            self.ad_landing_opened = None
            self.ad_landing_seconds = None
            self.reset_ad_wait()

    def _ad_sequence(self, context: str, *, handled_ad: bool = False, direct_watch: bool = False,
                     packet_done: Callable[[Frame], bool] | None = None) -> tuple[bool, Frame]:
        """处理一次广告及其后续弹窗；各任务保留各自的奖励分支。"""
        task_name = {"packet": "视频红包", "chest": "宝箱", "reservation": "预约云贝"}.get(context, context)
        manual_recovery = False
        idle_since = time.monotonic()
        generation = self.control.resume_generation
        misses = 0
        next_with_nodes = False
        direct_returns = 0
        pending = None

        def recognized(f: Frame) -> bool:
            if self._advert_page(f) or f.has("了解更多"):
                return True
            if not handled_ad:
                return False
            if self._reward_action(f, context) or self._ad_download_close(f) or self._video_reward_ready(f):
                return True
            if context == "reservation":
                return self.is_reservation(f)
            return bool(self.is_cloud(f) or self.is_cloud_entry_popup(f)
                        or (context == "packet" and self._next_reward_video(f)))

        while True:
            with_nodes = bool(self.node_reader and next_with_nodes)
            frame = pending if pending is not None else self.observe(use_nodes=with_nodes)
            pending = None
            next_with_nodes = False
            if generation != self.control.resume_generation:
                generation = self.control.resume_generation
                idle_since = time.monotonic()
                misses = 0
                manual_recovery = True
            reward = self._reward_action(frame, context)
            if not reward and (self.is_loading(frame) or not frame.hits):
                misses = 0
                if time.monotonic() - idle_since > self.options.load_timeout:
                    pending = self._review(recognized, f"{task_name}广告页面")
                    if pending is None:
                        self.pause(f"广告页面加载超时（任务：{task_name}）。请检查后继续。")
                    idle_since = time.monotonic()
                else:
                    self.sleep(0.8)
                continue

            if (not reward and handled_ad and context in ("packet", "chest")
                    and not self._continue_watching(frame) and not self._next_reward_video(frame)
                    and (self.is_cloud(frame) or self.is_cloud_entry_popup(frame)
                         or (self.vision.looks_like_reward_popup(frame) and frame.has("云贝", "VIP特权")))):
                frame = self.wait_cloud_entry(after_ad=context, packet_done=packet_done)
                reward = self._reward_action(frame, context)
                if not reward and not self._next_reward_video(frame):
                    self.log("广告结束后已确认任务页面，继续检查任务状态。")
                    return False, frame

            if not reward and handled_ad and context == "reservation" and self.is_reservation(frame):
                def reservation_ready(f: Frame) -> bool:
                    if self._reward_action(f, context):
                        return True
                    button = self.vision.reservation_button(f) if self.is_reservation(f) else None
                    return bool(button and button.state in ("reserve", "done"))

                frame = self.wait_for(reservation_ready, "预约奖励弹窗或预约状态更新",
                                      required_confirmations=1, interval=REVIEW_INTERVAL)
                reward = self._reward_action(frame, context)
                if not reward:
                    return False, frame

            if reward and reward.state == "claim":
                if not handled_ad:
                    self.pause("出现奖励弹窗，但本轮广告尚未确认完成。请手动处理广告和奖励，返回任务页面后继续。")
                    continue
                if not (frame.has("恭喜") and frame.has("获得")):
                    self.log("已结合云贝金额与按钮确认奖励弹窗。")
                amount = self.vision.reward_amount(frame, reward.rect)
                self.summary.mark_work()
                self.tap(reward.rect, "领取广告奖励")
                self.ad_stage = "claim_sent"
                after = self._after_claim(context)
                self.summary.add_reward(amount)
                detail = f"{amount} 云贝" if amount is not None else "金额未识别"
                if context == "packet":
                    # 与金额在同一个确认点结算，防止外层暂停恢复把成功回执降为未确认后再次计数。
                    self.summary.packet_rewards_confirmed += 1
                    self.packet_pending = None
                    self.log(f"广告阶段：红包奖励弹窗已领取（{detail}），已返回云贝中心；"
                             f"本次确认 {self.summary.packet_rewards_confirmed} 次，重新定位下一张红包。")
                else:
                    self.log(f"广告阶段：奖励弹窗已领取（{detail}），已返回任务页面，继续复核任务状态。")
                return True, after

            if reward and reward.state == "extra" and handled_ad:
                self.reset_ad_wait()
                self.ad_stage = "opening"
                if self.vision.reward_button(frame):
                    self.open_extra_reward_ad(frame)
                else:
                    self.tap(reward.rect, "观看额外奖励广告")
                    self.wait_ad_entry("额外奖励的广告页面")
                handled_ad = False
                direct_watch = False
                direct_returns = 0
                idle_since = time.monotonic()
                misses = 0
                continue

            keep_watching = self._continue_watching(frame)
            if keep_watching:
                button, total_hint = keep_watching
                direct_remaining = self._video_countdown(frame, refine=True, ad_only=True)
                previous_remaining = direct_remaining if direct_remaining is not None else self._video_countdown(frame, refine=True)
                if direct_remaining is not None:
                    direct_watch = True
                    self.ad_direct = True
                direct_returns = 0
                self.tap_hit(button, "广告尚未看完，点击继续观看")
                resumed = self.wait_for(
                    lambda f: not self._continue_watching(f)
                    and (self._video_countdown(f) is not None or self._advert_page(f) or self._video_reward_ready(f)
                         or self.vision.reward_button(f) is not None
                         or (self._page_changed(frame.image, f.image) and bool(f.hits)
                             and not self.is_cloud(f) and not self.is_reservation(f))),
                    "广告恢复播放",
                    use_nodes=False,
                )
                direct_remaining = self._video_countdown(resumed, refine=True, ad_only=True)
                remaining = direct_remaining if direct_remaining is not None else self._video_countdown(resumed, refine=True)
                if direct_remaining is not None:
                    direct_watch = True
                    self.ad_direct = True
                if remaining is None:
                    if self._video_reward_ready(resumed) or self.vision.reward_button(resumed) is not None:
                        if not handled_ad:
                            handled_ad = True
                            self.record_ad_wait()
                        idle_since = time.monotonic()
                        misses = 0
                        continue
                    remaining = previous_remaining if previous_remaining is not None else total_hint
                    if remaining is None:
                        self.pause("广告已恢复，但未识别到剩余时间。请确认播放完成后继续。")
                        manual_recovery = True
                        idle_since = time.monotonic()
                        continue
                    source = "弹窗中的剩余时间" if previous_remaining is not None else "弹窗中的完整时长"
                    self.log(f"恢复后倒计时暂未识别，按{source} {remaining} 秒等待。")
                completed_frame = self._wait_video_remaining(remaining, reference=resumed)
                if completed_frame is not None and not handled_ad:
                    handled_ad = True
                    self.record_ad_wait()
                idle_since = time.monotonic()
                misses = 0
                continue
            if context in ("packet", "chest") and self.is_cloud_entry_popup(frame):
                self.wait_cloud_entry()
                idle_since = time.monotonic()
                misses = 0
                continue
            if manual_recovery and ((context == "reservation" and self.is_reservation(frame))
                                    or (context in ("packet", "chest") and self.cloud_ready(frame))):
                self.log("已确认返回任务页面，继续复核任务状态。")
                return False, frame
            hit = self._next_reward_video(frame)
            if context == "packet" and hit and handled_ad:
                self.reset_ad_wait()
                self.ad_stage = "opening"
                self.tap_hit(hit, "红包：继续观看视频领取奖励")
                handled_ad = False
                direct_watch = False
                direct_returns = 0
                self.wait_ad_entry("继续观看的广告页面")
                idle_since = time.monotonic()
                misses = 0
                continue
            download_close = self._ad_download_close(frame)
            if handled_ad and download_close:
                self.tap(download_close, "关闭广告下载信息弹窗下方的圆形按钮")
                self.wait_for(lambda f: self._ad_download_action(f) is None and self._ad_download_close(f) is None,
                              "广告下载信息弹窗关闭",
                              use_nodes=False)
                idle_since = time.monotonic()
                misses = 0
                continue
            if (frame.has("了解更多") and self._video_countdown(frame, ad_only=True) is None
                    and not ((direct_watch or self.ad_direct)
                             and (self._direct_video_surface(frame) or self._same_direct_ad(frame)))):
                if self.close_popup(frame, "关闭广告结束页"):
                    idle_since = time.monotonic()
                misses = 0
                continue
            if handled_ad and self._video_countdown(frame, ad_only=True) is not None:
                direct_watch = True
                self.ad_direct = True
            if handled_ad and direct_watch:
                remaining = self._video_countdown(frame, refine=True, ad_only=True)
                direct_surface = remaining is not None or self._direct_video_surface(frame) or self._same_direct_ad(frame)
                if direct_surface or self._video_reward_ready(frame):
                    if remaining is not None and remaining > 0:
                        self._wait_video_remaining(remaining, reference=frame)
                    elif direct_returns == 0:
                        self.check_ad_resume()
                        self.device.back()
                        self.check_ad_resume()
                        self.log("视频广告等待完成，使用安卓返回。")
                        direct_returns = 1
                    elif direct_returns == 1 and direct_surface:
                        self.close_ad_top(frame, "安卓返回后广告仍在，点击右上角关闭")
                        direct_returns = 2
                    else:
                        pending = self._review(
                            lambda f: self._reward_action(f, context) or self._continue_watching(f)
                            or self.cloud_ready(f) or self.is_reservation(f) or self.is_cloud_entry_popup(f),
                            "视频广告返回后的页面")
                        if pending is None:
                            self.pause("视频广告返回后页面未能确认，请检查当前画面后继续。")
                    idle_since = time.monotonic()
                    misses = 0
                    continue
            if self._advert_page(frame) or self._same_direct_ad(frame) or (handled_ad and self._video_reward_ready(frame)
                                            and not self.is_cloud(frame) and not self.is_reservation(frame)):
                if handled_ad:
                    remaining = self._video_countdown(frame, refine=True)
                    if remaining is not None and remaining > 0:
                        self._wait_video_remaining(remaining, reference=frame)
                    else:
                        self.close_ad_top(frame, "关闭广告页面")
                else:
                    direct_remaining = self._video_countdown(frame, refine=True, ad_only=True)
                    if (direct_remaining is None and self.ad_direct and self.ad_wait_seconds is not None
                            and (self._direct_video_surface(frame) or self._same_direct_ad(frame))):
                        direct_remaining = self.ad_wait_seconds
                        self.log(f"当前顶部暂未读到秒数，使用广告入口识别的 {direct_remaining} 秒继续复核。")
                    direct_watch = direct_remaining is not None
                    self.ad_direct = direct_watch
                    direct_returns = 0
                    handled_ad, manual_landing = self.handle_one_ad(frame, direct_remaining)
                    manual_recovery = manual_recovery or manual_landing
                    if handled_ad:
                        self.record_ad_wait()
                idle_since = time.monotonic()
                misses = 0
                continue
            if time.monotonic() - idle_since > self.options.load_timeout:
                pending = self._review(recognized, f"{task_name}广告页面")
                if pending is None:
                    self.pause(f"广告页面暂未识别（任务：{task_name}）。请手动处理当前页面后继续。")
                idle_since = time.monotonic()
                misses = 0
                continue
            misses = 0 if with_nodes else misses + 1
            next_with_nodes = bool(self.node_reader and misses >= 2)
            self.sleep(0.8)

    def _score_panel(self, frame: Frame) -> bool:
        stars = frame.find_all("星", area=(0.02, 0.18, 0.55, 0.85))
        return any(re.search(r"[1-5]\s*星", hit.text) for hit in stars) and frame.has("写乐评", "旋律", "演唱", "歌词", "提交并评下一首", "完成评定")

    def _score_star(self, frame: Frame, row_y: int, value: int, initial: bool = False) -> None:
        # 两种星级布局：首次评总分在播放页中央；展开后各评分行在面板右侧。
        centers = (0.285, 0.381, 0.477, 0.573, 0.669) if initial else (0.483, 0.579, 0.675, 0.771, 0.867)
        x = centers[value - 1]
        rect = (int(frame.w * (x - 0.023)), int(row_y - frame.h * 0.015), int(frame.w * 0.046), int(frame.h * 0.03))
        self.tap(rect, f"选择 {value} 星")

    def _group_stars(self, frame: Frame) -> list[list[tuple[int, int]]]:
        points = self.vision.stars(frame, (0.38, 0.18, 0.97, 0.86))
        groups: list[list[tuple[int, int]]] = []
        for point in points:
            group = next((g for g in groups if abs(g[0][1] - point[1]) < frame.h * 0.018), None)
            if group is None:
                groups.append([point])
            else:
                group.append(point)
        return [sorted(group) for group in groups if len(group) >= 4]

    def _rating_screen(self, frame: Frame) -> bool:
        if frame.has("云贝中心", "任务中心", "赚云贝"):
            return False
        return (self._score_panel(frame)
                or (frame.elapsed_seconds() is not None and frame.has("聆听", "评定", "1/5")))

    def _select_scores(self, frame: Frame) -> Frame:
        overall = random.randint(self.options.rating_star_min, self.options.rating_star_max)
        if self._score_panel(frame):
            hit = next(hit for hit in frame.find_all("星", area=(0.02, 0.18, 0.55, 0.85))
                       if re.search(r"[1-5]\s*星", hit.text))
            self._score_star(frame, hit.center[1], overall)
        else:
            self._score_star(frame, int(frame.h * 0.837), overall, initial=True)

        def overall_selected(f: Frame) -> bool:
            for hit in f.find_all("星", area=(0.02, 0.18, 0.55, 0.85)):
                match = re.search(r"([1-5])\s*星", hit.text)
                if match and int(match.group(1)) == overall:
                    return True
            return False

        frame = self.wait_for(overall_selected, f"总体评分更新为 {overall} 星", use_nodes=False,
                              settle_seconds=RATING_SETTLE_SECONDS, required_confirmations=1)
        self.log(f"本首总体评分：{overall} 星。")
        labels = ("旋律", "演唱", "歌词")
        completed: set[str] = set()

        def visible_labels(f: Frame) -> dict[str, Hit]:
            visible = {}
            for label in labels:
                for hit in f.find_all(label, area=(0.02, 0.18, 0.48, 0.90)):
                    if re.fullmatch(label + r"(?:评分|评定)?[：:]?", compact(hit.text)):
                        visible[label] = hit
                        break
            return visible

        def unknown_star_rows(f: Frame, visible: dict[str, Hit]) -> bool:
            total = next((hit for hit in f.find_all("星", area=(0.02, 0.18, 0.55, 0.85))
                          if re.search(r"[1-5]\s*星", hit.text)), None)
            known_y = [hit.center[1] for hit in visible.values()]
            if total:
                known_y.append(total.center[1])
            return any(not any(abs(group[0][1] - y) < f.h * 0.035 for y in known_y)
                       for group in self._group_stars(f))

        def panel_bottom(f: Frame) -> bool:
            return bool(f.find("写乐评", "写评论", "提交并评下一首", "完成评定", area=(0.02, 0.18, 0.98, 1.0)))

        def score_page(f: Frame) -> bool:
            return (not self.is_home(f) and not self.is_cloud(f) and not f.has("评定完成", "任务中心")
                    and bool(f.find("星", "旋律", "演唱", "歌词", "写乐评", "写评论", "提交并评下一首", "完成评定")))

        def score_target(f: Frame) -> bool:
            visible = visible_labels(f)
            return any(label not in completed for label in visible) or panel_bottom(f) or unknown_star_rows(f, visible)

        fast_search = dict(use_nodes=False, settle_seconds=RATING_SETTLE_SECONDS,
                           required_confirmations=1, search_window=1.5)
        while True:
            frame = self.find_on_scrolling_page(score_target, "评分子项或面板底部", "歌曲评分页",
                                                guard=score_page, initial_frame=frame, **fast_search)
            visible = visible_labels(frame)
            label = next((name for name in labels if name in visible and name not in completed), None)
            if label:
                value = random.randint(max(1, overall - 1), min(5, overall + 1))
                self._score_star(frame, visible[label].center[1], value)

                def score_selected(f: Frame) -> bool:
                    confirmed_row = visible_labels(f).get(label)
                    return bool(confirmed_row and self.vision.selected_star_count(f, confirmed_row.center[1]) == value)

                frame = self.wait_for(score_selected, f"“{label}”评分更新为 {value} 星", use_nodes=False,
                                      settle_seconds=RATING_SETTLE_SECONDS, required_confirmations=1)
                self.log(f"{label}：{value} 星。")
                completed.add(label)
                continue

            if unknown_star_rows(frame, visible):
                self.sleep(0.6)
                frame = self.observe(use_nodes=False, settle_seconds=RATING_SETTLE_SECONDS)
                if score_page(frame) and unknown_star_rows(frame, visible_labels(frame)):
                    self.log("发现尚未识别名称的评分行，继续确认。")
                    result = self.wait_for(
                        lambda f: score_page(f) and not unknown_star_rows(f, visible_labels(f)),
                        "评分子项识别", manual_override="请手动完成本首的子项评分后点击继续。",
                        use_nodes=False, settle_seconds=RATING_SETTLE_SECONDS, required_confirmations=1,
                    )
                    if result is None:
                        return self.observe(use_nodes=False, settle_seconds=RATING_SETTLE_SECONDS)
                    frame = result
                continue

            if panel_bottom(frame):
                self.sleep(0.6)
                latest = self.observe(use_nodes=False, settle_seconds=RATING_SETTLE_SECONDS)
                if not score_page(latest) or not panel_bottom(latest):
                    frame = latest
                    continue
                visible = visible_labels(latest)
                if any(label not in completed for label in visible) or unknown_star_rows(latest, visible):
                    frame = latest
                    continue
                if not completed:
                    self.log("本曲只识别到总体评分。")
                return latest

    def _wait_song_ready(self, target_seconds: int) -> Frame:
        def confirmed(f: Frame) -> bool:
            seconds = f.elapsed_seconds()
            return (self._rating_screen(f) and seconds is not None and seconds >= target_seconds
                    and not f.has("后才可评定", "后可评定"))

        start = time.monotonic()
        generation = self.control.resume_generation
        region = None
        while True:
            partial = region is not None
            frame = self.observe(use_nodes=False, settle_seconds=RATING_SETTLE_SECONDS, region=region)
            if generation != self.control.resume_generation:
                generation = self.control.resume_generation
                start = time.monotonic()
                if partial:
                    frame = self.observe(use_nodes=False, settle_seconds=RATING_SETTLE_SECONDS)
                    region = None
                    partial = False
            if partial and (self.is_loading(frame) or not self._rating_screen(frame)):
                frame = self.observe(use_nodes=False, settle_seconds=RATING_SETTLE_SECONDS)
                region = None
                partial = False
            seconds = frame.elapsed_seconds()
            ready = (not self.is_loading(frame) and ((self._score_panel(frame)
                     and (self.rating_wait_complete or (seconds is not None and seconds >= target_seconds)))
                     or (self._rating_screen(frame) and seconds is not None and seconds >= target_seconds
                         and not frame.has("后才可评定", "后可评定"))))
            if partial and ready:
                # 点击前重新确认完整页面，避免局部画面遗漏弹窗或页面变化。
                frame = self.observe(use_nodes=False, settle_seconds=RATING_SETTLE_SECONDS)
                region = None
                seconds = frame.elapsed_seconds()
            if not self.is_loading(frame) and self._score_panel(frame):
                if self.rating_wait_complete or (seconds is not None and seconds >= target_seconds):
                    return frame
                if seconds is None:
                    reviewed = self._review(confirmed, "歌曲已播放时长")
                    if reviewed is not None:
                        return reviewed
                    self.pause(f"评分面板已展开，无法确认本首达到目标播放时长 {target_seconds} 秒。"
                               "请返回歌曲播放页面并保持播放，然后点击继续。")
                    start = time.monotonic()
                    region = None
                    continue
            rating_page = not self.is_loading(frame) and self._rating_screen(frame)
            if rating_page and seconds is not None and seconds >= target_seconds and not frame.has("后才可评定", "后可评定"):
                return frame
            if rating_page and region is None:
                region = self.vision.rating_progress_area(frame)
            if time.monotonic() - start > max(90, target_seconds + self.options.load_timeout):
                reviewed = self._review(confirmed, "歌曲已播放时长")
                if reviewed is not None:
                    return reviewed
                self.pause(f"未能确认歌曲已经播放 {target_seconds} 秒，请确认歌曲正常播放且时长足够，然后点击继续。")
                start = time.monotonic()
                region = None
                continue
            # 接近目标时恢复短间隔，前段减少 OCR 次数。
            interval = min(4.0, max(1.0, target_seconds - 1.0 - seconds)) if rating_page and seconds is not None and seconds < target_seconds - 1 else 1.0
            self.sleep(interval)

    def rate_songs(self) -> None:
        self.log(f"开始音乐合伙人歌曲评定：目标 {self.options.rating_count} 首。")
        frame = self.wait_for(lambda f: self.page_kind(f) not in ("未知页面", "加载中"), "歌曲评定任务起点")
        self.log(f"已确认当前页面：{self.page_kind(frame)}。")
        if not self.rating_task_started:
            if not self.is_home(frame):
                self.log("歌曲评定从首页开始，先返回网易云首页。")
                self.back_to_home()
                frame = self.last_frame
            self.rating_task_started = True
        if not (self.is_music_task_center(frame) or self._rating_screen(frame)):
            if not self.is_home(frame):
                self.back_to_home()
            def home_card_visible(f: Frame) -> bool:
                anchor = f.find("音乐合伙人")
                return bool(anchor and anchor.y + anchor.h < f.h * 0.78)
            frame = self.find_on_scrolling_page(home_card_visible, "首页的音乐合伙人", "网易云首页", guard=self.is_home)
            anchor = frame.find("音乐合伙人")
            x = int(frame.w * 0.08)
            y = anchor.y + anchor.h + int(frame.h * 0.02)
            self.tap((x, y, int(frame.w * 0.78), int(frame.h * 0.08)), "打开音乐合伙人")
            frame = self.wait_for(lambda f: self.is_music_task_center(f)
                                  or (not self.is_home(f) and not self.is_cloud(f) and f.has("前往评定", "周小结")), "音乐合伙人页面")
        if frame.has("前往评定", "周小结") and not self.is_music_task_center(frame):
            frame = self.find_on_scrolling_page(
                lambda f: bool(f.find("前往评定", "推荐新歌曲")), "前往评定按钮", "音乐合伙人周小结",
                guard=lambda f: not self.is_home(f) and not self.is_cloud(f) and not self.is_music_task_center(f),
            )
            button = frame.find("前往评定", "推荐新歌曲")
            self.tap_hit(button, "从周小结进入评定任务")
            frame = self.wait_for(self.is_music_task_center, "音乐合伙人任务中心")
        if self.is_music_task_center(frame):
            self.log("已确认音乐合伙人任务页，查找歌曲评定入口。")
            frame = self.find_on_scrolling_page(
                lambda f: bool(f.find("评定今日歌曲", "开始评定", "继续评定")), "歌曲评定入口", "音乐合伙人任务中心",
                guard=self.is_music_task_view,
            )
            button = frame.find("评定今日歌曲", "开始评定", "继续评定")
            if self.options.rating_count == 5 and "继续评定" in compact(button.text):
                self.log("任务中心显示继续评定，前 5 首每日任务已完成。")
                self.back_to_home()
                return
            else:
                self.tap_hit(button, "进入歌曲评定")
                self.wait_for(self._rating_screen, "歌曲评定页面", use_nodes=False,
                              settle_seconds=RATING_SETTLE_SECONDS)
        if self.node_reader:
            self.log("评分页使用画面识别，星级确认后立即检查可见子项。")
        count = 0
        while True:
            if self.rating_wait_target is None:
                self.rating_wait_target = random.randint(self.options.rating_listen_min, self.options.rating_listen_max)
                self.log(f"本首听歌目标：{self.rating_wait_target} 秒（设置区间 {self.options.rating_listen_min}～{self.options.rating_listen_max} 秒）。")
            frame = self._wait_song_ready(self.rating_wait_target)
            self.rating_wait_complete = True
            frame = self._select_scores(frame)
            frame = self.find_on_scrolling_page(
                lambda f: bool(f.find("提交并评下一首", "完成评定", area=(0.08, 0.45, 0.95, 1.0))),
                "提交或完成评定按钮", "歌曲评分页",
                guard=lambda f: not self.is_home(f) and not self.is_cloud(f) and not f.has("评定完成", "任务中心"),
                initial_frame=frame, use_nodes=False, settle_seconds=RATING_SETTLE_SECONDS,
                required_confirmations=1, search_window=1.5,
            )
            button = frame.find("提交并评下一首", "完成评定", area=(0.08, 0.45, 0.95, 1.0))
            finish = "完成评定" in compact(button.text)
            self.summary.mark_work()
            self.tap_hit(button, "完成本首评分" if finish else "提交并评下一首")
            if finish:
                result = self.wait_for(lambda f: f.has("评定完成") or self.is_music_task_center(f), "评定完成弹窗或任务中心",
                                       use_nodes=False, settle_seconds=RATING_SETTLE_SECONDS)
                count += 1
                self.summary.rated_songs += 1
                self.rating_wait_target = None
                self.rating_wait_complete = False
                self.log(f"已确认本次提交 {count} 首。")
                if not self.is_music_task_center(result) and not result.find("继续评定"):
                    result = self._review(lambda f: self.is_music_task_center(f)
                                          or (f.has("评定完成") and f.find("继续评定")), "评定完成按钮") or result
                if result.has("评定完成") and result.find("继续评定"):
                    if self.options.rating_count == 5:
                        hit = result.find("返回查看更多")
                        if hit:
                            self.tap_hit(hit, "每日 5 首已完成")
                        else:
                            self.device.back()
                        self.back_to_home()
                        return
                    self.tap_hit(result.find("继续评定"), "继续评定其余歌曲")
                    self.wait_for(self._rating_screen, "继续评定后的歌曲页面", use_nodes=False,
                                  settle_seconds=RATING_SETTLE_SECONDS)
                    continue
                if self.is_music_task_center(result):
                    self.log("已返回任务中心，本轮评定结束。")
                    self.back_to_home()
                    return
                self.pause("评定结果页面与预期不同，请处理后继续。")
            else:
                self.wait_for(lambda f: self._rating_screen(f) and not self._score_panel(f) and f.elapsed_seconds() is not None,
                              "下一首歌曲", use_nodes=False, settle_seconds=RATING_SETTLE_SECONDS)
                count += 1
                self.summary.rated_songs += 1
                self.rating_wait_target = None
                self.rating_wait_complete = False
                self.log(f"已确认本次提交 {count} 首，并进入下一首歌曲。")

    def explore_songs(self) -> None:
        self.log("开始探索小众歌曲。")
        self.cloud_from_home()
        frame, row, button = self.find_cloud_action(("探索小众歌曲",), ("已完成", "已领取", "去听歌", "去完成"))
        if any(word in compact(button.text) for word in ("已完成", "已领取")):
            self.log("探索小众歌曲已经完成。")
            return
        self.summary.mark_work()
        self.tap_hit(button, "进入探索小众歌曲")
        if self.node_reader:
            self.log("探索歌曲播放期间使用画面识别，避免动态页面的控件导出拖慢计时。")
        self.log("播放等待期间局部识别歌曲进度，切歌前确认完整页面。")
        frame = self.wait_for(self.is_explore_page, "探索歌曲页面", use_nodes=False)
        unchanged = 0
        last_progress = None
        while True:
            frame = self.observe(use_nodes=False)
            if self.is_loading(frame) or not self.is_explore_page(frame):
                self.wait_for(self.is_explore_page, "探索歌曲页面加载", use_nodes=False)
                continue
            progress = frame.song_progress()
            if progress == (10, 10) and frame.has("今日任务已完成"):
                self.log("探索歌曲显示 10/10 且今日任务已完成。")
                self.device.back()
                self.wait_cloud_entry()
                self.check_chest()
                return
            if progress is None:
                self.wait_for(lambda f: f.song_progress() is not None, "探索歌曲进度", use_nodes=False)
                continue
            if progress == last_progress:
                unchanged += 1
            else:
                unchanged = 0
            if unchanged >= 3:
                updated = self._review(lambda f: self.is_explore_page(f) and f.song_progress()
                                       and (f.song_progress() != progress or
                                            (f.song_progress() == (10, 10) and f.has("今日任务已完成"))),
                                       "探索歌曲进度变化")
                unchanged = 0
                if updated is not None:
                    continue
                self.pause("歌曲进度多次没有变化，请检查播放和任务状态后继续。")
            last_progress = progress
            duration = random.uniform(self.options.explore_min, self.options.explore_max)
            self.log(f"探索进度 {progress[0]}/{progress[1]}，本首等待 {duration:.1f} 秒（设置区间 {self.options.explore_min}～{self.options.explore_max} 秒）。")
            played = 0.0
            generation = self.control.resume_generation
            wait_generation = generation
            while played < duration:
                observed_at = time.monotonic()
                frame = self.observe(use_nodes=False, region=(0.0, 0.0, 1.0, 0.30))
                if generation != self.control.resume_generation:
                    generation = self.control.resume_generation
                    played = 0.0
                    observed_at = time.monotonic()
                    frame = self.observe(use_nodes=False)
                elif (self.is_loading(frame) or not self.is_explore_page(frame)
                      or frame.song_progress() is None or frame.song_progress() == (10, 10)):
                    frame = self.observe(use_nodes=False)
                if frame.song_progress() == (10, 10) and frame.has("今日任务已完成"):
                    break
                if self.is_loading(frame) or not self.is_explore_page(frame):
                    self.wait_for(self.is_explore_page, "探索歌曲页面", use_nodes=False)
                    played = 0.0
                    continue
                if not self.vision.music_playing(frame):
                    self.wait_for(
                        lambda f: self.is_explore_page(f) and (self.vision.music_playing(f) or (f.song_progress() == (10, 10) and f.has("今日任务已完成"))),
                        "歌曲播放状态",
                        use_nodes=False,
                    )
                    played = 0.0
                    continue
                played += time.monotonic() - observed_at
                step = min(4.0, duration - played)
                if step > 0:
                    self.sleep(step)
                    if generation != self.control.resume_generation:
                        generation = self.control.resume_generation
                        played = 0.0
                        continue
                    played += step
            if played >= duration and wait_generation == self.control.resume_generation:
                self.summary.finish_explore_wait(progress[0])
            frame = self.observe(use_nodes=False)
            if frame.song_progress() == (10, 10) and frame.has("今日任务已完成"):
                continue
            if self.is_loading(frame) or not self.is_explore_page(frame):
                self.wait_for(self.is_explore_page, "切歌前的探索歌曲页面", use_nodes=False)
                continue
            if not self.vision.music_playing(frame):
                self.wait_for(lambda f: self.is_explore_page(f) and (self.vision.music_playing(f)
                              or (f.song_progress() == (10, 10) and f.has("今日任务已完成"))), "切歌前的播放状态", use_nodes=False)
                continue
            w, h = frame.w, frame.h
            x = int(w * random.uniform(0.68, 0.75))
            self.device.swipe((x, int(h * 0.44)), (x + random.randint(-int(w * 0.02), int(w * 0.02)), int(h * 0.19)), random.uniform(0.20, 0.30))
            self.log("已执行切歌手势，等待探索页面加载。")
            self.wait_for(self.is_explore_page, "探索歌曲页面", use_nodes=False)

    def is_explore_page(self, frame: Frame) -> bool:
        return (not self.is_home(frame) and not self.is_cloud(frame) and frame.song_progress() is not None
                and frame.has("今日已听", "听歌赚云贝", "今日任务已完成"))

    def find_reservation_button(self):
        previous = None

        def matches(frame: Frame) -> bool:
            nonlocal previous
            button = self.vision.reservation_button(frame)
            if not button:
                previous = None
                return False
            if previous is not None:
                px, py, pw, ph = previous.rect
                x, y, w, h = button.rect
                if (button.state != previous.state or abs(x - px) > frame.w * 0.03
                        or abs(y - py) > frame.h * 0.03 or abs(w - pw) > frame.w * 0.04
                        or abs(h - ph) > frame.h * 0.02):
                    previous = button
                    return False
            previous = button
            return True

        frame = self.find_on_scrolling_page(
            matches, "预约页底部的实际按钮", "预约领云贝页面", guard=self.is_reservation, max_swipes=5,
            confirm_with_nodes=True,
        )
        return frame, self.vision.reservation_button(frame)

    def reserve_reward(self) -> None:
        self.log("开始预约领云贝。")
        frame = self.wait_for(
            lambda f: self.page_kind(f) not in ("未知页面", "加载中"),
            "预约任务起点页面",
        )
        self.log(f"已确认预约任务起点：{self.page_kind(frame)}。")
        if self.is_reservation(frame):
            self.log("当前已在预约页面，先确认底部按钮状态。")
        else:
            self.cloud_from_home()
            frame, row, button = self.find_cloud_action(("预约领云贝",), ("已预约", "去领取", "去完成"))
            if "已预约" in compact(button.text):
                self.log("云贝中心的预约任务行显示已预约。")
                return
            self.tap_hit(button, "点击预约领云贝行的按钮")
            self.wait_for(self.is_reservation, "预约领云贝页面")
            self.log("已确认进入预约页面。")

        claimed = False
        reserved = False

        def updated(f: Frame) -> bool:
            current = self.vision.reservation_button(f) if self.is_reservation(f) else None
            return bool(current and (current.state == "done" or (not reserved and current.state == "reserve")))

        while True:
            frame, button = self.find_reservation_button()
            if button.state == "claim":
                if claimed or reserved:
                    if not self._review(updated, "预约领取状态", required_confirmations=2):
                        self.pause("预约页面仍显示红色‘立即领取’，请确认奖励状态后继续。")
                    continue
                self.log("已确认预约主按钮：红色‘立即领取’。")
                self.summary.mark_work()
                self.tap(button.rect, "领取今天的预约奖励")
                reward = self.wait_for(
                    lambda f: f.has("恭喜") and f.has("获得") and bool(f.find("看广告加倍", "加倍领取云贝")),
                    "预约奖励弹窗及广告按钮",
                )
                self.tap_hit(reward.find("看广告加倍", "加倍领取云贝"), "预约：观看今天的加倍广告")
                claimed, _ = self.ad_sequence("reservation", "预约加倍广告页面")
                self.log("广告阶段：已回到预约页，重新核对领取和预约按钮。")
                continue
            if button.state == "reserve":
                if reserved:
                    if not self._review(updated, "明日预约状态", required_confirmations=2):
                        self.pause("预约后主按钮仍显示‘立即预约’，请确认预约状态后继续。")
                    continue
                self.log("已确认预约主按钮：红色‘立即预约’。")
                self.tap(button.rect, "预约明日云贝")
                popup = self.wait_for(lambda f: f.has("明日可领", "明日可領"), "明日可领弹窗")
                self.close_popup(popup, "关闭预约弹窗，跳过额外视频")
                self.wait_for(self.is_reservation, "关闭弹窗后的预约页面")
                reserved = True
                continue
            if button.state == "done":
                self.log("已确认预约主按钮为灰色‘明日来领’，返回云贝中心。")
                self.device.back()
                self.wait_cloud_entry()
                self.log("预约完成，已回到云贝中心。")
                self.check_chest()
                return

    def _envelope_region(self, frame: Frame) -> tuple[float, float] | None:
        header = frame.find("看视频赚云贝", "看視頻賺雲貝")
        if not header:
            return None
        top = (header.y + header.h) / frame.h + 0.015
        if top + 0.11 > 0.98:
            return None
        return top, min(0.98, top + 0.16)

    def _packet_row(self, frame: Frame) -> _PacketRow | None:
        """只读取当前中心页红包行；每次截图重新确定区域，不沿用广告前的纵坐标。"""
        region = self._envelope_region(frame)
        if not region or not self.cloud_ready(frame) or frame.has("再看一个视频"):
            return None
        top, bottom = region
        following = frame.find("做任务得云贝", "做任務得雲貝")
        if following and top < following.y / frame.h < bottom:
            bottom = following.y / frame.h
        if bottom - top < 0.065:
            return None
        area = (0.0, top, 1.0, bottom)
        claims = tuple(self.vision.claim_envelopes(frame, top, bottom))
        gray = tuple(x + w / 2 for x, _, w, _ in self.vision.done_envelopes(frame, top, bottom))
        locked = tuple(sorted(hit.center[0] for hit in frame.find_all("待解锁", "待解鎖", area=area)))
        header = frame.find("看视频赚云贝", "看視頻賺雲貝")
        section = (0.0, header.y / frame.h if header else top, 1.0, bottom)
        end_text = bool(frame.find("已全部领取", "全部已领取", "全部领取完毕", "红包已领完", "今日已领完",
                                   "已全部領取", "全部已領取", area=section))
        if not (claims or gray or locked or end_text or frame.find("已领取", "已領取", area=area)):
            return None

        # 红色仅用于否决“全灰”：模板漏读领取图标或 OCR 漏掉待解锁时，不能按已完成处理。
        strip = frame.image[int(frame.h * top):int(frame.h * bottom), :]
        red = strip[:, :, 2].astype(np.int16)
        warm = (red >= 165) & (red - strip[:, :, 1] >= 35) & (red - strip[:, :, 0] >= 30)
        visible_red = np.count_nonzero(warm.mean(axis=0) >= 0.15) >= frame.w * 0.025
        open_text = any(re.fullmatch(r"(?:领|領|可领取|可領取|领取|領取)\d*", compact(hit.text))
                        for hit in frame.hits if top * frame.h <= hit.center[1] <= bottom * frame.h)
        clear = not (claims or locked or visible_red or open_text)

        # 仅供无回执时交叉复核：金额必须来自唯一可领卡片图标正下方，而非顶部余额或邻卡。
        amount = None
        if len(claims) == 1:
            x, y, w, h = claims[0]
            values = {int(compact(hit.text)) for hit in frame.hits
                      if hit.score >= 0.85 and re.fullmatch(r"[1-9]\d{0,5}", compact(hit.text))
                      and abs(hit.center[0] - (x + w / 2)) <= w * 0.70
                      and y + h * 0.85 < hit.center[1] < min(bottom * frame.h, y + h * 2.4)}
            if len(values) == 1:
                amount = next(iter(values))
        return _PacketRow(top, bottom, claims, gray, locked, bool(visible_red or open_text),
                          (frame.w, frame.h), self.control.resume_generation,
                          clear and end_text, amount, self.cloud_balance(frame))

    @staticmethod
    def _packet_gray_progress(old: _PacketRow, new: _PacketRow) -> bool:
        # 没有弹窗回执时，不能仅凭原位置、金额变化、一个邻近灰包或余额变化推断成功。
        # 只接受可交叉印证的灰态进展；下一张可在任意位置，金额不明确时宁可请求人工核实。
        if (old.generation != new.generation or old.screen != new.screen
                or abs(old.top - new.top) > 0.015 or abs(old.bottom - new.bottom) > 0.015
                or old.amount is None or old.balance is None or new.balance != old.balance + old.amount
                or len(new.gray) != len(old.gray) + 1):
            return False
        # 原灰卡必须都能对齐，且至少有一个未变的邻卡作参照；滚动或重排无法对应就不认领。
        tolerance = old.screen[0] * 0.025
        if not old.gray and not any(abs(a - b) <= tolerance for a in old.locked for b in new.locked):
            return False
        if any(not any(abs(x - y) <= tolerance for y in new.gray) for x in old.gray):
            return False
        added = [x for x in new.gray if not any(abs(x - y) <= tolerance for y in old.gray)]
        x, _, w, _ = old.claims[0]
        if len(added) != 1 or abs(added[0] - (x + w / 2)) > tolerance:
            return False
        if new.claims:
            return new.amount is not None and new.amount != old.amount
        return not new.has_red

    def _packet_after_ad(self, frame: Frame) -> bool:
        # 只是允许退出等待、重新读行，不在这个回调里点击、结算或宣告任务完成。
        row = self._packet_row(frame)
        return bool(row and (row.finished or row.gray_only or
                            (self.packet_pending and self._packet_gray_progress(self.packet_pending, row))))

    def _stable_packet_row(self, initial: Frame | None = None) -> tuple[Frame, _PacketRow]:
        """以相邻两张新截图确认当前可操作项；平移、弹窗或恢复后不使用旧点击区域。"""
        generation = self.control.resume_generation
        previous = self._packet_row(initial) if initial is not None else None

        def stable(frame: Frame) -> bool:
            nonlocal previous
            if generation != self.control.resume_generation:
                raise RetryTask()
            row = self._packet_row(frame)
            old, previous = previous, row
            if old is None or row is None:
                return False
            if (old.screen != row.screen or abs(old.top - row.top) > 0.015 or abs(old.bottom - row.bottom) > 0.015
                    or len(old.claims) != len(row.claims)
                    or any(abs(x - a) > frame.w * 0.02 or abs(y - b) > frame.h * 0.015
                           for (x, y, _, _), (a, b, _, _) in zip(old.claims, row.claims))
                    or (old.amount is not None and row.amount is not None and old.amount != row.amount)):
                return False
            same_neighbors = ((len(old.gray), len(old.locked), old.has_red, old.finished)
                              == (len(row.gray), len(row.locked), row.has_red, row.finished)
                              and all(abs(a - b) <= frame.w * 0.02
                                      for a, b in zip(old.gray + old.locked, row.gray + row.locked)))
            if not row.claims and not same_neighbors:
                return False
            # 邻卡或数字 OCR 波动不阻塞已重新定位的可领卡，但不把单帧识别结果当无回执证据。
            if not same_neighbors or old.amount != row.amount:
                row.amount = None
            if not same_neighbors or old.balance != row.balance:
                row.balance = None
            return True

        frame = self.wait_for(stable, "当前红包行稳定显示", required_confirmations=1, use_nodes=False)
        if frame is None or previous is None:
            raise RetryTask()
        return frame, previous

    @staticmethod
    def _packet_strip(frame: Frame, row: _PacketRow) -> np.ndarray:
        region = frame.image[int(frame.h * row.top):int(frame.h * row.bottom), :]
        return cv2.resize(region, (256, 48), interpolation=cv2.INTER_AREA)

    def _find_packet(self, frame: Frame, row: _PacketRow) -> tuple[_PacketRow, bool]:
        # 先读当前行，已前移的下一张红包可直接使用，不必把旧红包滑回屏内。
        if row.claims or row.finished:
            return row, row.finished
        generation = row.generation
        gray_everywhere = row.gray_only
        both_edges = True
        for toward_right in (True, False):
            still = 0
            for _ in range(10):
                self.control.checkpoint()
                if generation != self.control.resume_generation:
                    raise RetryTask()
                before = self._packet_strip(frame, row)
                self.swipe_envelopes(row.top, row.bottom, toward_right=toward_right)
                frame, row = self._stable_packet_row()
                if row.claims or row.finished:
                    return row, row.finished
                gray_everywhere = gray_everywhere and row.gray_only
                diff = float(np.mean(cv2.absdiff(before, self._packet_strip(frame, row))))
                still = still + 1 if diff < 2.5 else 0
                if still >= 2:
                    break
            else:
                both_edges = False
        # 一次滑动无变化、单张灰包、混有待解锁或识别不全，均不能宣告全部领取。
        return row, both_edges and gray_everywhere

    def packets_task(self) -> None:
        self.log("开始看视频赚云贝。")
        self.cloud_from_home()
        while True:
            frame = self.find_on_scrolling_page(
                lambda f: self._envelope_region(f) is not None,
                "“看视频赚云贝”及红包行", "云贝中心", guard=self.cloud_ready,
            )
            generation = self.control.resume_generation
            frame, row = self._stable_packet_row(frame)
            if self.packet_pending and self._packet_gray_progress(self.packet_pending, row):
                self.packet_pending = None
                self.summary.packet_states_confirmed += 1
                self.log("任务状态：灰色已领取卡片增加，金额与余额变化相符；仅记录状态，不补计弹窗或金额。")
                self.check_chest()
                continue

            row, finished = self._find_packet(frame, row)
            self.control.checkpoint()
            if generation != self.control.resume_generation:
                raise RetryTask()
            if finished:
                self.packet_pending = None
                evidence = "红包行明确显示已全部领取" if row.finished else "双向检查红包行仅见灰色已领取，未见可领或待解锁"
                self.log(f"{evidence}；本次确认领取弹窗 {self.summary.packet_rewards_confirmed} 次，"
                         f"独立确认灰色状态 {self.summary.packet_states_confirmed} 次。")
                return

            if self.packet_pending:
                # 包括领取请求后人工恢复、已知页面恢复引起的 RetryTask。继续之前必须明确授权重选。
                self.pause("未核实上一红包是否领取，未自动重领或计入奖励。请先在模拟器确认结果，"
                           "回到红包行；确认可重新选择当前可领红包后点继续，不确定请停止。")
                self.packet_pending = None
                raise RetryTask()
            if not row.claims:
                def has_action(f: Frame) -> bool:
                    current = self._packet_row(f)
                    return bool(current and (current.claims or current.finished))
                if self._review(has_action, "红包行的领取按钮或全部领取提示", required_confirmations=2) is None:
                    self.pause("暂未找到可领取的红包，也未确认全部领取。请检查待解锁项，回到红包行后继续。")
                    raise RetryTask()
                continue

            self.packet_pending = row
            self.tap(row.claims[0], "领取当前解锁的红包")
            claimed, _ = self.ad_sequence("packet", "红包广告页面", packet_done=self._packet_after_ad)
            if claimed or self.packet_pending is None:
                # 真正的回执已经结算，不再检查广告前的位置，也不要求灰色旧包仍在视野内。
                self.check_chest()
                continue
            self.log("未确认本次奖励弹窗，重新读取红包行；未核实前不会自动重领。")

    def capture_balance_checkpoint(self, stage: str) -> None:
        """到云贝中心读取余额，保留正在进行的评分或广告等页面。"""
        while True:
            try:
                frame = self.wait_for(lambda f: self.page_kind(f) not in ("未知页面", "加载中"), f"{stage}余额采集的起始页面")
                kind = self.page_kind(frame)
                if stage == "运行前" and self.options.rating:
                    if kind == "云贝中心" and self.summary.last_balance_generation == 0 and self.summary.last_balance is not None:
                        self.summary.start_balance = self.summary.last_balance
                        self.log(f"运行前云贝余额：{self.summary.start_balance}。")
                    else:
                        self.log("歌曲评定排在首位，先从首页执行；运行前余额未额外采集，余额汇总可能不完整。")
                    return
                if kind not in ("首页", "侧边栏", "云贝中心", "云贝弹窗"):
                    self.log(f"{stage}余额采集暂跳过：当前是{kind}，保留当前页面；汇总会标明覆盖范围。")
                    return
                checking = self.checking_chest
                self.checking_chest = True
                try:
                    self.cloud_from_home()
                    before = self.summary.balance_readings
                    self.wait_cloud_entry()
                    deadline = time.monotonic() + min(6.0, float(self.options.load_timeout))
                    while self.summary.balance_readings == before and time.monotonic() < deadline:
                        self.sleep(0.8)
                        self.observe(use_nodes=False)
                finally:
                    self.checking_chest = checking
                if self.summary.balance_readings == before:
                    self._review(lambda f: self.summary.balance_readings > before, f"{stage}云贝余额")
                if self.summary.balance_readings == before:
                    self.pause(f"{stage}云贝余额未能识别。请确认云贝中心余额已完整显示，然后点击继续；"
                               "若继续后仍无法识别，本次汇总会标记余额未知。")
                    before = self.summary.balance_readings
                    deadline = time.monotonic() + min(6.0, float(self.options.load_timeout))
                    while self.summary.balance_readings == before and time.monotonic() < deadline:
                        self.observe(use_nodes=False)
                        if self.summary.balance_readings == before:
                            self.sleep(0.8)
                if self.summary.balance_readings > before:
                    balance = self.summary.last_balance
                    if stage == "运行前":
                        self.summary.start_balance = balance
                    else:
                        self.summary.end_balance = balance
                    self.log(f"{stage}云贝余额：{balance}。")
                else:
                    self.log(f"{stage}云贝余额暂未识别，继续执行；汇总会标明余额未知。")
                return
            except Stopped:
                raise
            except RetryTask:
                self.log(f"重新确认{stage}余额采集页面。")

    def run(self) -> None:
        if not self.summary.initial_checkpoint_attempted:
            self.control.stage = "运行前余额"
            self.capture_balance_checkpoint("运行前")
            self.summary.initial_checkpoint_attempted = True
        tasks = [
            ("歌曲评定", self.options.rating, self.rate_songs),
            ("探索小众歌曲", self.options.explore, self.explore_songs),
            ("预约领云贝", self.options.reserve, self.reserve_reward),
            ("看视频赚云贝", self.options.packets, self.packets_task),
        ]
        if self.options.chest and not any(enabled for _, enabled, _ in tasks):
            tasks.append(("云贝宝箱", True, self.cloud_from_home))
        for name, enabled, task in tasks:
            if not enabled:
                continue
            self.current_task = name
            self.control.stage = name
            try:
                while True:
                    try:
                        task()
                        break
                    except Stopped:
                        raise
                    except RetryTask:
                        self.log(f"重新识别任务：{name}。")
                    except Exception as exc:
                        self.log(traceback.format_exc())
                        self.pause(f"{name}遇到操作异常：{type(exc).__name__}: {exc}\n请处理当前画面后点击继续。")
            finally:
                self.current_task = None
            if name not in self.summary.handled_tasks:
                self.summary.handled_tasks.append(name)
            if self.chest_pending and self.options.chest_timing == "after_task":
                self.control.stage = "云贝宝箱"
                self.log(f"当前任务“{name}”已结束，开始检查宝箱。")
                while self.chest_pending:
                    try:
                        self.cloud_from_home()
                        self.chest_pending = False
                    except Stopped:
                        raise
                    except RetryTask:
                        self.log("重新识别宝箱页面。")
                    except Exception as exc:
                        self.log(traceback.format_exc())
                        self.pause(f"宝箱处理遇到异常：{type(exc).__name__}: {exc}\n请处理当前画面后继续。")
        self.control.stage = "运行后余额"
        self.capture_balance_checkpoint("运行后")
        self.log("所选任务执行结束。")
