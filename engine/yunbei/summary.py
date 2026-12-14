from __future__ import annotations

import time


class RunSummary:
    """一次点击开始至结束之间的已确认统计，重试任务时继续沿用。"""

    def __init__(self, rating: bool, explore: bool, pc_signin: bool = False, mobile: bool = True,
                 packets: bool = False) -> None:
        self.started_at = time.monotonic()
        self.pc_signin_enabled = pc_signin
        self.mobile_enabled = mobile
        self.pc_sign_state = "未确认"
        self.pc_checkin_state = "未确认"
        self.rating_enabled = rating
        self.explore_enabled = explore
        self.packets_enabled = packets
        self.rated_songs = 0
        self.advertisements = 0
        self.packet_rewards_confirmed = 0
        self.packet_states_confirmed = 0
        self.handled_tasks: list[str] = []
        self.explore_first: int | None = None
        self.explore_last: int | None = None
        self.explore_candidate: int | None = None
        self.explore_candidate_count = 0
        self.explore_waited: set[int] = set()
        self.reward_total = 0
        self.reward_amounts = 0
        self.reward_unknown = 0
        self.work_generation = 0
        self.first_balance: int | None = None
        self.first_balance_generation: int | None = None
        self.last_balance: int | None = None
        self.last_balance_generation: int | None = None
        self.start_balance: int | None = None
        self.end_balance: int | None = None
        self.balance_candidate: tuple[int, int] | None = None
        self.balance_candidate_count = 0
        self.balance_readings = 0
        self.initial_checkpoint_attempted = False

    def mark_work(self) -> None:
        """记录可能影响云贝余额的操作，判断余额采样覆盖范围。"""
        self.work_generation += 1

    def see_explore_progress(self, current: int, total: int) -> None:
        if total != 10 or not 0 <= current <= total:
            return
        if self.explore_candidate == current:
            self.explore_candidate_count += 1
        else:
            self.explore_candidate = current
            self.explore_candidate_count = 1
        if self.explore_candidate_count < 2:
            return
        if self.explore_first is None:
            self.explore_first = self.explore_last = current
        elif current > self.explore_last:
            self.explore_last = current
            self.mark_work()

    def see_balance(self, amount: int) -> None:
        candidate = (amount, self.work_generation)
        if self.balance_candidate == candidate:
            self.balance_candidate_count += 1
        else:
            self.balance_candidate = candidate
            self.balance_candidate_count = 1
        if self.balance_candidate_count < 2:
            return
        if self.first_balance is None:
            self.first_balance = amount
            self.first_balance_generation = self.work_generation
        self.last_balance = amount
        self.last_balance_generation = self.work_generation
        self.balance_readings += 1

    def finish_explore_wait(self, progress: int) -> None:
        if progress not in self.explore_waited:
            self.explore_waited.add(progress)
            self.mark_work()

    def add_reward(self, amount: int | None) -> None:
        if amount is None:
            self.reward_unknown += 1
        else:
            self.reward_amounts += 1
            self.reward_total += amount

    def notification_summary(self) -> str:
        parts = []
        if self.pc_signin_enabled:
            parts.append(f"签到{self.pc_sign_state}，乐签{self.pc_checkin_state}")
        if self.rating_enabled:
            parts.append(f"确认评定 {self.rated_songs} 首")
        if self.explore_enabled:
            parts.append(f"探索等待 {len(self.explore_waited)} 首")
        if self.mobile_enabled:
            parts.append(f"广告等待 {self.advertisements} 次")
            if self.start_balance is not None and self.end_balance is not None:
                parts.append(f"云贝净变化 {self.end_balance - self.start_balance:+d}")
        return "，".join(parts) or "暂无统计"

    def report(self, log, status: str) -> None:
        elapsed = int(time.monotonic() - self.started_at)
        log(f"========== 本次运行汇总（{status}） ==========")
        log(f"运行时长：{elapsed // 60} 分 {elapsed % 60} 秒（包含暂停时间）。")
        if self.handled_tasks:
            log("已处理任务：" + "、".join(self.handled_tasks) + "（包含本次开始前已完成的任务）。")
        if self.pc_signin_enabled:
            log(f"电脑端签到：{self.pc_sign_state}；黑胶乐签打卡：{self.pc_checkin_state}。")
        if not self.mobile_enabled:
            log("========================================")
            return
        if self.pc_signin_enabled:
            log("电脑端签到先于模拟器余额采集，余额变化未覆盖签到之前的奖励。")
        if self.rating_enabled:
            log(f"音乐合伙人：已确认提交评定 {self.rated_songs} 首。")
        if self.explore_enabled:
            if self.explore_first is None:
                log("探索小众歌曲：本次未识别到播放进度。")
            else:
                log(f"探索小众歌曲：完成设置的听歌等待 {len(self.explore_waited)} 首；页面进度 {self.explore_first}/10 → {self.explore_last}/10。")
        if self.rating_enabled and self.explore_enabled and self.explore_first is not None:
            total = self.rated_songs + len(self.explore_waited)
            log(f"听歌任务合计：{total} 次（按任务次数统计，同一歌曲可能重复）。")
        log(f"广告：已完成等待 {self.advertisements} 次；人工处理及未确认的次数可能未计入。")
        if self.packets_enabled:
            log(f"视频红包：确认领取弹窗 {self.packet_rewards_confirmed} 次；仅以灰色状态和余额交叉确认 {self.packet_states_confirmed} 次（不补计弹窗或金额）。")
            log("同一次领取不重复记入两项；无法核实的领取或人工处理不推算金额。")
        if self.start_balance is not None and self.end_balance is not None:
            delta = self.end_balance - self.start_balance
            log(f"云贝余额净变化：{delta:+d}（运行前 {self.start_balance} → 运行后 {self.end_balance}）。")
            log("余额净变化包含这段时间内的其他领取或消耗。")
        elif (self.first_balance is not None and self.last_balance is not None
              and self.first_balance_generation != self.last_balance_generation):
            delta = self.last_balance - self.first_balance
            log(f"云贝余额变化：{delta:+d}（{self.first_balance} → {self.last_balance}），仅覆盖本次运行中的部分时段。")
        else:
            balance = f"；最近识别到 {self.last_balance}" if self.last_balance is not None else ""
            log(f"云贝余额：未取得可比较的运行前后余额{balance}，净变化未知。")
        if self.reward_amounts or self.reward_unknown:
            log(f"已确认领取的奖励弹窗：{self.reward_amounts + self.reward_unknown} 次；其中已识别 {self.reward_total} 云贝，{self.reward_unknown} 次金额未识别。")
            log("弹窗金额与余额净变化是两种统计口径，不能相加。")
        else:
            log("奖励弹窗：本次没有记录到已确认领取的金额。")
        log("========================================")
