"""rollbot 核心轮询调度与人数阈值判定引擎。"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from enum import Enum
import threading
from typing import Any, Callable

from .client import SubmissionOutcome, SubmissionResult, TronclassClient
from .models import (
    ApiError,
    AttendanceKind,
    Course,
    Profile,
    RollbotError,
    RollcallItem,
    SCHOOL_TIMEZONE,
    SessionExpiredError,
    SubmissionRejectedError,
    UncertainSubmissionError,
    meets_threshold,
)


def _ignore_log(_message: str) -> None:
    """默认静默日志回调。"""


class TrackState(Enum):
    """单次签到在机器人生命周期中的追踪状态。"""

    PENDING = "pending"
    DONE_ALREADY_SIGNED = "already_signed"
    DONE_SUBMITTED = "submitted"
    DONE_DRY_RUN = "dry_run"
    DONE_UNCERTAIN = "uncertain"
    DONE_UNSUPPORTED = "unsupported"
    DONE_FAILED = "failed"


@dataclass(frozen=True)
class BotConfig:
    """轮询机器人运行配置：参数 A 为轮询间隔秒数，参数 B 为人数百分比阈值。"""

    interval_seconds: float
    threshold_percent: float
    course_id: str | None = None
    dry_run: bool = False
    max_polls: int | None = None
    max_relogins: int = 3


@dataclass
class BotStats:
    """轮询运行统计计数。"""

    poll_count: int = 0
    submitted_count: int = 0
    dry_run_count: int = 0
    already_signed_count: int = 0
    uncertain_count: int = 0
    failed_count: int = 0
    skipped_unsupported_count: int = 0
    relogin_count: int = 0


def _format_percent(value: float) -> str:
    text = f"{value:.2f}".rstrip("0").rstrip(".")
    return text or "0"


def _format_ratio(item: RollcallItem) -> str:
    if item.summary is None:
        return "未能获取名单人数"
    if item.summary.total <= 0 or item.summary.percent is None:
        return "0/0 (暂无名单)"
    return f"{item.summary.signed}/{item.summary.total} ({item.summary.percent:.1f}%)"


class RollBotEngine:
    """按 A 秒轮询进行中签到，并在人数达到 B% 时执行自动签到的核心引擎。"""

    def __init__(
        self,
        *,
        client: TronclassClient,
        profile: Profile,
        config: BotConfig,
        relogin: Callable[[], Any] | None = None,
        log: Callable[[str], None] = _ignore_log,
        now: Callable[[], datetime] | None = None,
        wait: Callable[[float], Any] | None = None,
    ) -> None:
        self.client = client
        self.profile = profile
        self.config = config
        self._relogin = relogin
        self._log = log
        self._now = now if now is not None else (lambda: datetime.now(SCHOOL_TIMEZONE))
        self._wait = wait
        self.stats = BotStats()

        self._states: dict[str, TrackState] = {}
        self._logged_filtered: set[str] = set()
        self._logged_ended_uncertain: set[str] = set()
        self._courses_cache: list[Course] | None = None
        self._courses_refreshed_for: set[str] = set()
        self._consecutive_relogins = 0

    def _current_time(self) -> datetime:
        current = self._now()
        if current.tzinfo is None:
            return current.replace(tzinfo=SCHOOL_TIMEZONE)
        return current

    def _stamp(self) -> str:
        return self._current_time().astimezone(SCHOOL_TIMEZONE).strftime("%H:%M:%S")

    def _label(self, item: RollcallItem) -> str:
        course = item.course_name or (f"课程 {item.course_id}" if item.course_id else "未知课程")
        cid = item.course_id or "未知"
        return f"{course} (课程ID: {cid} | 签到ID: {item.id} | {item.kind.value})"

    def _handle_relogin(self) -> None:
        if self._relogin is None:
            raise SessionExpiredError("登录已失效，未配置自动重新登录")
        if self._consecutive_relogins >= self.config.max_relogins:
            raise RollbotError(
                f"连续自动重新登录已达 {self.config.max_relogins} 次仍失败，停止轮询"
            )
        self._consecutive_relogins += 1
        self.stats.relogin_count += 1
        self._log(
            f"[WARN] [{self._stamp()}] 会话已失效，正在第 {self._consecutive_relogins} 次自动重新登录..."
        )
        session = self._relogin()
        self.client = session.client
        self.profile = session.profile
        self._courses_cache = None

    def _call_with_relogin(self, action: Callable[[], Any]) -> Any:
        while True:
            try:
                return action()
            except SessionExpiredError:
                self._handle_relogin()

    def _resolve_course_id(self, item: RollcallItem) -> RollcallItem:
        """当活动接口未附带 course_id 时，按课程名从本学期课程唯一反查。"""
        if item.course_id or not item.course_name:
            return item

        if self._courses_cache is None:
            self._courses_cache = self._call_with_relogin(self.client.get_courses)

        matches = [c for c in self._courses_cache if c.name == item.course_name]
        if not matches and item.id not in self._courses_refreshed_for:
            self._courses_refreshed_for.add(item.id)
            self._courses_cache = self._call_with_relogin(self.client.get_courses)
            matches = [c for c in self._courses_cache if c.name == item.course_name]

        if len(matches) == 1:
            return replace(item, course_id=matches[0].id)
        return item

    def _observe_uncertain(self, item: RollcallItem, current_now: datetime) -> None:
        """对已发出 PUT 但待确认的条目仅做只读观察，绝不重发 PUT。"""
        if item.is_answered:
            self._states[item.id] = TrackState.DONE_SUBMITTED
            self.stats.uncertain_count = max(0, self.stats.uncertain_count - 1)
            self.stats.submitted_count += 1
            self._log(f"[SUCCESS] [{self._stamp()}] 核对确认签到成功：{self._label(item)}")
            return

        if item.id in self._logged_ended_uncertain:
            return

        try:
            detail = self._call_with_relogin(
                lambda: self.client.fetch_rollcall_detail(item, self.profile.id, current_now)
            )
        except ApiError:
            return

        if detail.is_answered:
            self._states[item.id] = TrackState.DONE_SUBMITTED
            self.stats.uncertain_count = max(0, self.stats.uncertain_count - 1)
            self.stats.submitted_count += 1
            self._log(f"[SUCCESS] [{self._stamp()}] 核对确认签到成功：{self._label(detail)}")
        elif detail.has_ended(current_now):
            self._logged_ended_uncertain.add(item.id)
            self._log(
                f"[WARN] [{self._stamp()}] 待确认签到已结束，仍未确认本人状态，请手动核对：{self._label(detail)}"
            )

    def _submit_item(self, detail: RollcallItem, current_now: datetime, ratio_text: str, threshold_text: str) -> None:
        if detail.kind == AttendanceKind.NUMBER:
            self._log(
                f"[INFO] [{self._stamp()}] {self._label(detail)}：人数 {ratio_text} >= 阈值 {threshold_text}%，"
                f"准备提交数字签到（签到码 {detail.number_code}）"
            )
        else:
            self._log(
                f"[INFO] [{self._stamp()}] {self._label(detail)}：人数 {ratio_text} >= 阈值 {threshold_text}%，"
                "准备提交雷达签到"
            )

        try:
            if detail.kind == AttendanceKind.NUMBER:
                result: SubmissionResult = self.client.submit_number_rollcall(
                    detail, self.profile.id, current_now
                )
            else:
                result = self.client.submit_radar_rollcall(detail)
        except SessionExpiredError:
            self._handle_relogin()
            self._log(
                f"[WARN] [{self._stamp()}] 提交时会话失效并已重新登录，下轮将继续处理：{self._label(detail)}"
            )
            return
        except UncertainSubmissionError as error:
            self._states[detail.id] = TrackState.DONE_UNCERTAIN
            self.stats.uncertain_count += 1
            self._log(f"[WARN] [{self._stamp()}] {self._label(detail)}：{error}")
            return
        except (SubmissionRejectedError, ApiError) as error:
            self._states[detail.id] = TrackState.DONE_FAILED
            self.stats.failed_count += 1
            self._log(f"[ERROR] [{self._stamp()}] {self._label(detail)}：{error}")
            return

        if result.outcome == SubmissionOutcome.CONFIRMED_SUCCESS:
            self._states[detail.id] = TrackState.DONE_SUBMITTED
            self.stats.submitted_count += 1
            self._log(f"[SUCCESS] [{self._stamp()}] {self._label(detail)}：{result.message}")
        elif result.outcome == SubmissionOutcome.UNCERTAIN:
            self._states[detail.id] = TrackState.DONE_UNCERTAIN
            self.stats.uncertain_count += 1
            self._log(f"[WARN] [{self._stamp()}] {self._label(detail)}：{result.message}")
        else:
            self._states[detail.id] = TrackState.DONE_FAILED
            self.stats.failed_count += 1
            self._log(f"[ERROR] [{self._stamp()}] {self._label(detail)}：{result.message}")

    def poll_once(self) -> None:
        """执行单轮轮询：拉取进行中签到、评估人数阈值并按需提交。"""
        self.stats.poll_count += 1
        current_now = self._current_time()

        try:
            items = self._call_with_relogin(
                lambda: self.client.get_active_rollcalls(self.profile.id)
            )
        except ApiError as error:
            self._log(f"[WARN] [{self._stamp()}] 第 {self.stats.poll_count} 轮查询失败：{error}")
            return

        self._consecutive_relogins = 0

        if not items:
            self._log(
                f"[INFO] [{self._stamp()}] 第 {self.stats.poll_count} 轮检查完成：当前无进行中的签到"
            )
            return

        threshold_text = _format_percent(self.config.threshold_percent)

        for raw_item in items:
            item = raw_item
            if self.config.course_id is not None and not item.course_id:
                try:
                    item = self._resolve_course_id(item)
                except ApiError:
                    pass

            if self.config.course_id is not None and item.course_id != self.config.course_id:
                if item.id not in self._logged_filtered:
                    self._logged_filtered.add(item.id)
                    self._log(f"[INFO] [{self._stamp()}] 忽略非目标课程签到：{self._label(item)}")
                continue

            state = self._states.get(item.id, TrackState.PENDING)
            if state == TrackState.DONE_UNCERTAIN:
                self._observe_uncertain(item, current_now)
                continue
            if state != TrackState.PENDING:
                continue

            if item.is_answered:
                self._states[item.id] = TrackState.DONE_ALREADY_SIGNED
                self.stats.already_signed_count += 1
                self._log(f"[INFO] [{self._stamp()}] 本人已完成签到，跳过：{self._label(item)}")
                continue

            if not item.is_active(current_now):
                continue

            if item.kind == AttendanceKind.OTHER:
                self._states[item.id] = TrackState.DONE_UNSUPPORTED
                self.stats.skipped_unsupported_count += 1
                self._log(
                    f"[WARN] [{self._stamp()}] 暂不支持自动签到的类型（{item.kind.value}），已跳过：{self._label(item)}"
                )
                continue

            try:
                detail = self._call_with_relogin(
                    lambda: self.client.fetch_rollcall_detail(item, self.profile.id, current_now)
                )
            except ApiError as error:
                self._log(
                    f"[WARN] [{self._stamp()}] 获取签到详情失败，下轮重试：{self._label(item)}（{error}）"
                )
                continue

            if detail.is_answered:
                self._states[detail.id] = TrackState.DONE_ALREADY_SIGNED
                self.stats.already_signed_count += 1
                self._log(f"[INFO] [{self._stamp()}] 详情核对显示本人已签到，跳过：{self._label(detail)}")
                continue

            if not detail.is_active(current_now):
                continue

            if detail.kind not in (AttendanceKind.NUMBER, AttendanceKind.RADAR):
                self._states[detail.id] = TrackState.DONE_UNSUPPORTED
                self.stats.skipped_unsupported_count += 1
                self._log(
                    f"[WARN] [{self._stamp()}] 暂不支持自动签到的类型（{detail.kind.value}），已跳过：{self._label(detail)}"
                )
                continue

            ratio_text = _format_ratio(detail)
            if not meets_threshold(detail.summary, self.config.threshold_percent):
                self._log(
                    f"[INFO] [{self._stamp()}] {self._label(detail)}：已签到 {ratio_text} < 阈值 {threshold_text}%，继续等待"
                )
                continue

            if detail.kind == AttendanceKind.NUMBER and not detail.number_code:
                self._log(
                    f"[WARN] [{self._stamp()}] {self._label(detail)}：人数已达 {ratio_text} >= {threshold_text}%，"
                    "但暂未获取到数字签到码，下轮继续检查"
                )
                continue

            if self.config.dry_run:
                code_note = f"，签到码 {detail.number_code}" if detail.number_code else ""
                self._log(
                    f"[SUCCESS] [{self._stamp()}] [演练模式] {self._label(detail)}："
                    f"人数 {ratio_text} >= 阈值 {threshold_text}%{code_note}，模拟签到成功（未实际提交）"
                )
                self._states[detail.id] = TrackState.DONE_DRY_RUN
                self.stats.dry_run_count += 1
                continue

            self._submit_item(detail, current_now, ratio_text, threshold_text)

    def run(self, stop_event: threading.Event | None = None) -> BotStats:
        """持续轮询直至达到 max_polls 或收到停止事件。"""
        event = stop_event if stop_event is not None else threading.Event()
        wait_fn = self._wait if self._wait is not None else event.wait

        while not event.is_set():
            if self.config.max_polls is not None and self.stats.poll_count >= self.config.max_polls:
                break
            self.poll_once()
            if event.is_set():
                break
            if self.config.max_polls is not None and self.stats.poll_count >= self.config.max_polls:
                break
            wait_fn(self.config.interval_seconds)

        return self.stats
