"""任务执行入口，保留识别模型的会话内复用。"""
from __future__ import annotations

import os
import time
import traceback
from datetime import datetime
from pathlib import Path

import cv2

from yunbei.control import Stopped
from yunbei.mumu import MuMuDevice
from yunbei.mumu_manager import MuMuAutoStart, MuMuManager
from yunbei.notifications import context
from yunbei.pc_signin import PCSignIn
from yunbei.power import SleepGuard
from yunbei.paths import CONFIG_PATH, LOG_DIR
from yunbei.runner import Options, Runner
from yunbei.summary import RunSummary
from yunbei.vision import Vision


LOG_DIR.mkdir(parents=True, exist_ok=True)


def options_from(settings: dict) -> Options:
    if not 10 <= settings["load_timeout"] <= 180:
        raise ValueError("页面加载等待上限请填写 10～180 秒。")
    if not 1 <= settings["review_seconds"] <= 30:
        raise ValueError("复核等待时长请填写 1～30 秒。")
    if not 1 <= settings["settle_seconds"] <= 30:
        raise ValueError("操作后等待请填写 1～30 秒。")
    if not 1 <= settings["ocr_threads"] <= 8:
        raise ValueError("OCR 线程数请填写 1～8。")
    if settings["pc_signin"] and not 10 <= settings["pc_launch_timeout"] <= 600:
        raise ValueError("电脑客户端启动等待上限请填写 10～600 秒。")
    if settings["mumu_auto"] and not 10 <= settings["mumu_start_timeout"] <= 600:
        raise ValueError("MuMu 启动等待上限请填写 10～600 秒。")
    if settings["rating"] and not 1 <= settings["rating_star_min"] <= settings["rating_star_max"] <= 5:
        raise ValueError("总体星级区间请填写 1～5 星，最小值不能大于最大值。")
    if settings["rating"] and not 15 <= settings["rating_listen_min"] <= settings["rating_listen_max"] <= 3600:
        raise ValueError("歌曲评定的听歌时长请填写 15～3600 秒，最小值不能大于最大值。")
    if settings["explore"] and not 1 <= settings["explore_min"] <= settings["explore_max"] <= 3600:
        raise ValueError("探索每首等待区间请填写 1～3600 秒，最小值不能大于最大值。")
    mobile = any(settings[key] for key in ("rating", "explore", "reserve", "packets", "chest"))
    if mobile and not settings["path"]:
        raise ValueError("请先选择 MuMu 安装目录。")
    if mobile and settings["ui_nodes"] and not Path(settings["adb_file"].strip('"')).is_file():
        raise ValueError("启用控件辅助前，请点击“设置 ADB”并选择有效的 adb.exe。")
    if mobile and settings["ui_nodes"] and not settings["adb_address"]:
        raise ValueError("启用控件辅助前，请点击“设置 ADB”并填写对应实例的端口。")
    if not (settings["pc_signin"] or mobile):
        raise ValueError("请至少选择一项任务。")
    return Options(
        pc_signin=settings["pc_signin"], pc_directory=settings["pc_directory"],
        pc_launch_timeout=settings["pc_launch_timeout"], pc_close_after=settings["pc_close_after"],
        mumu_auto=settings["mumu_auto"], mumu_start_timeout=settings["mumu_start_timeout"],
        mumu_close_after=settings["mumu_close_after"],
        rating=settings["rating"], rating_count=settings["rating_count"], explore=settings["explore"],
        rating_star_min=settings["rating_star_min"], rating_star_max=settings["rating_star_max"],
        rating_listen_min=settings["rating_listen_min"], rating_listen_max=settings["rating_listen_max"],
        explore_min=settings["explore_min"], explore_max=settings["explore_max"],
        reserve=settings["reserve"], packets=settings["packets"], chest=settings["chest"],
        chest_video=settings["chest_mode"] == "video", chest_timing=settings["chest_timing"],
        load_timeout=settings["load_timeout"], settle_seconds=settings["settle_seconds"],
        review_seconds=settings["review_seconds"] if settings["auto_review"] else 0,
        ui_nodes=settings["ui_nodes"], ocr_threads=min(settings["ocr_threads"], os.cpu_count() or 1),
        use_gpu=settings["use_gpu"], prevent_sleep=settings["prevent_sleep"],
    )


class TaskRuntime:
    def log(self, message: str) -> None:
        self.logger.info(message)
        self.queue.put(("log", f"{datetime.now():%H:%M:%S}  {message}"))

    def notify_pause(self, message: str) -> None:
        # 在工作线程发出事件，避免主窗口的模态提示框阻塞远端通知。
        self._notify_event("pause", message)
        self.queue.put(("pause", message))

    def _notify_event(self, event: str, message: str) -> None:
        cfg = self.notifications.settings
        if self.closing or not cfg.enabled or event not in cfg.events:
            return
        run = self._run_summary
        task = self.control.stage
        instance = "电脑端" if not run.mobile_enabled or task == "电脑端签到与乐签" else (
            f"MuMu #{self.shared_connection['instance']}")
        if event == "done":
            task = "、".join(run.handled_tasks) or "所选任务"
        data = context(event, task, message, instance, int(time.monotonic() - run.started_at),
                       run.notification_summary())
        self.notifications.publish(event, run.started_at, data)

    def run_worker(self, options: Options) -> None:
        guard = SleepGuard() if options.prevent_sleep else None
        mobile = any((options.rating, options.explore, options.reserve, options.packets, options.chest))
        summary = RunSummary(options.rating, options.explore, options.pc_signin, mobile, packets=options.packets)
        self._run_summary = summary
        status = "已停止"
        try:
            if options.use_gpu:
                self.control.stage = "检查 GPU 组件"
                import onnxruntime as ort
                if "DmlExecutionProvider" not in ort.get_available_providers():
                    raise RuntimeError("请关闭助手并运行 tools 文件夹内的 Install-GPU.bat，或取消勾选 GPU 加速。")
            if guard:
                self.control.stage = "设置防休眠"
                while True:
                    self.control.checkpoint()
                    try:
                        guard.acquire()
                        self.log("已开启防止系统自动休眠；显示器可按系统设置关闭。")
                        break
                    except OSError as exc:
                        self.control.pause_for_help(f"开启防止系统休眠失败：{exc}\n可点击继续重试，或停止任务并取消勾选后重新开始。")
            status = self._run_worker(options, summary)
        except Stopped:
            self.log("已停止。")
        except Exception as exc:
            self.log(traceback.format_exc())
            detail = f"程序遇到异常：{type(exc).__name__}: {exc}"
            self._notify_event("error", detail)
            self.queue.put(("fatal", detail))
            status = "运行异常"
        finally:
            if guard and guard.active:
                try:
                    guard.release()
                    self.log("已解除防止系统休眠，恢复系统原有的休眠设置。")
                except OSError as exc:
                    self.log(f"解除防止休眠请求失败：{exc}；工作线程退出时该请求将结束。")
            summary.report(self.log, status)
        if status == "任务执行结束":
            self._notify_event("done", summary.notification_summary())
        elif status == "已停止":
            self._notify_event("stop", "已手动停止本次任务。")
        self.queue.put(("finished", status))

    def _get_vision(self, options: Options) -> Vision:
        if (self.vision_cache is not None and self.vision_threads == options.ocr_threads
                and self.vision_gpu == options.use_gpu):
            self.log(f"复用已加载的 OCR 模型（{'GPU DirectML' if options.use_gpu else 'CPU'}，线程数 {options.ocr_threads}）。")
            return self.vision_cache
        self.vision_cache = None
        self.vision_threads = None
        self.vision_gpu = None
        self.log(f"正在初始化本地 OCR（{'GPU DirectML' if options.use_gpu else 'CPU'}，线程数 {options.ocr_threads}）；首次使用可能需要下载识别模型。")
        while True:
            self.control.checkpoint()
            try:
                vision = Vision(ocr_threads=options.ocr_threads, use_gpu=options.use_gpu)
                self.vision_cache = vision
                self.vision_threads = options.ocr_threads
                self.vision_gpu = options.use_gpu
                return vision
            except Exception as exc:
                self.control.pause_for_help(f"本地 OCR 初始化失败：{type(exc).__name__}: {exc}\n请检查依赖或网络后继续。")

    def _run_worker(self, options: Options, summary: RunSummary) -> str:
        if options.pc_signin:
            self.control.stage = "电脑端签到与乐签"
            while True:
                self.control.checkpoint()
                try:
                    self.queue.put(("status", "运行中"))
                    vision = self._get_vision(options)
                    PCSignIn(options.pc_directory, options.pc_launch_timeout, options.load_timeout,
                             vision, self.control, summary, LOG_DIR, close_after=options.pc_close_after,
                             review_seconds=options.review_seconds).run()
                    summary.handled_tasks.append("电脑端签到与乐签")
                    break
                except Stopped:
                    raise
                except Exception as exc:
                    self.log(traceback.format_exc())
                    self.control.pause_for_help(f"电脑端签到遇到异常：{type(exc).__name__}: {exc}\n处理后点击继续，将重新识别当前页面。")
        if not summary.mobile_enabled:
            self.log("所选任务执行结束。")
            return "任务执行结束"
        while True:
            device = None
            self.control.stage = "准备 MuMu"
            try:
                while True:
                    self.control.checkpoint()
                    starter = None
                    try:
                        path = self.shared_connection["path"]
                        instance = self.shared_connection["instance"]
                        if options.mumu_auto:
                            vision = self._get_vision(options)
                            starter = MuMuAutoStart(path, instance, options.mumu_start_timeout,
                                                   self.control, self._on_mumu_connection, vision)
                            device = starter.prepare()
                        else:
                            device = MuMuDevice(path, instance, self.control, self._on_mumu_connection)
                            device.connect()
                        break
                    except Stopped:
                        raise
                    except Exception as exc:
                        if device:
                            device.close()
                            device = None
                        message = f"准备 MuMu 失败：{type(exc).__name__}: {exc}\n请确认模拟器、安装目录和多开编号后点击继续。"
                        if starter and starter.last_image is not None:
                            filename = LOG_DIR / f"MuMu启动需要处理_{datetime.now():%Y%m%d_%H%M%S}.png"
                            cv2.imencode(".png", starter.last_image)[1].tofile(str(filename))
                            message += f"\n画面已保存在：{filename}"
                        self.control.pause_for_help(message)
                vision = self._get_vision(options)
                if options.ui_nodes:
                    self.log("已启用控件辅助：运行时通过 ADB 读取节点，截图和操作使用 MuMu 原生接口。")
                else:
                    self.log("控件辅助未启用；本次仅使用 MuMu 截图、触控和 OCR。")
                self.queue.put(("status", "运行中"))
                self.control.stage = "模拟器任务"
                runner = Runner(device, vision, self.control, options, LOG_DIR, summary, self.shared_connection)
                runner.run()
                if options.mumu_close_after:
                    self.control.stage = "关闭 MuMu"
                    self._close_mumu_after_task(device, runner.last_image)
                return "任务执行结束"
            except Stopped:
                self.log("已停止。")
                return "已停止"
            except Exception as exc:
                self.log(traceback.format_exc())
                self.vision_cache = None
                self.vision_threads = None
                self.vision_gpu = None
                vision = None
                try:
                    self.control.pause_for_help(f"程序遇到异常：{type(exc).__name__}: {exc}\n处理后点击继续将重新连接并识别任务。")
                except Stopped:
                    self.log("已停止。")
                    return "已停止"
            finally:
                if device:
                    device.close()

    def _close_mumu_after_task(self, device: MuMuDevice, last_image) -> None:
        path, instance = str(device.root), device.instance
        disconnected = False
        while True:
            self.control.checkpoint()
            try:
                if not disconnected:
                    device.close()
                    disconnected = True
                MuMuManager(path, instance).shutdown_instance(self.control)
                return
            except Stopped:
                raise
            except Exception as exc:
                self.log(traceback.format_exc())
                message = (f"任务已完成，但关闭 MuMu 实例 #{instance} 失败：{type(exc).__name__}: {exc}\n"
                           "可手动关闭当前实例或检查后点击继续；继续会重新检查并尝试关闭，不会重新执行任务。")
                if last_image is not None:
                    filename = LOG_DIR / f"MuMu关闭需要处理_{datetime.now():%Y%m%d_%H%M%S}.png"
                    try:
                        cv2.imencode(".png", last_image)[1].tofile(str(filename))
                        message += f"\n最后画面已保存在：{filename}"
                    except (OSError, cv2.error) as image_error:
                        message += f"\n保存最后画面失败：{image_error}"
                self.control.pause_for_help(message)

    @staticmethod
    def _mumu_key(path: str, instance: int) -> tuple[str, int]:
        return os.path.normcase(os.path.normpath(path)), int(instance)

    def _on_mumu_connection(self, connected: bool, path: str, instance: int) -> None:
        self.queue.put(("mumu_connection", (connected, self._mumu_key(path, instance))))
