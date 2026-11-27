"""签到领域模型、时间解析、名单统计与阈值判定纯函数。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from enum import Enum
import re
from typing import Any


SCHOOL_TIMEZONE = timezone(timedelta(hours=8))

# 线上诊断日志表明进行中活动状态可能为 "in_progress"，历史或模拟接口也可能返回 "active"
ACTIVE_ACTIVITY_STATUSES = frozenset({"active", "in_progress", "ongoing"})
ENDED_ACTIVITY_STATUSES = frozenset({"finished", "ended", "closed"})
ALL_ACTIVITY_STATUSES = ACTIVE_ACTIVITY_STATUSES | ENDED_ACTIVITY_STATUSES

SIGNED_STATUSES = frozenset(
    {"on_call", "on_call_fine", "on_call_late", "present", "attended", "late"}
)
PERSONAL_STATUSES = SIGNED_STATUSES | frozenset({"absent"})

_ISO_FRAC_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:?\d{2})?$"
)


class RollbotError(Exception):
    """rollbot 基础业务与通信异常，错误信息不包含敏感凭据。"""


class SessionExpiredError(RollbotError):
    """登录会话已失效、重定向到登录页或需要重新认证。"""


class ApiError(RollbotError):
    """学校接口请求失败、返回异常状态码或响应格式无法解析。"""


class SubmissionRejectedError(RollbotError):
    """服务端明确拒绝本次签到提交（可确认未成功）。"""


class UncertainSubmissionError(RollbotError):
    """已发起提交请求但结果尚不确定（网络中断、超时或 5xx），禁止自动重发 PUT。"""


class AttendanceKind(Enum):
    """签到方式类型。"""

    NUMBER = "数字签到"
    RADAR = "雷达签到"
    OTHER = "其他签到"
    UNKNOWN = "未知形式"


@dataclass(frozen=True)
class Profile:
    """/api/profile 返回的用户资料。"""

    id: str
    account: str
    name: str
    email: str = ""

    def matches(self, username: str) -> bool:
        """核验配置账号是否与已登录资料中的学号或邮箱一致。"""
        cleaned = username.strip()
        if not cleaned:
            return False
        if self.account == cleaned:
            return True
        return bool(self.email) and self.email.casefold() == cleaned.casefold()


@dataclass(frozen=True)
class Course:
    """本学期课程基本信息。"""

    id: str
    name: str


@dataclass(frozen=True)
class AttendanceSummary:
    """班级出勤人数去重汇总，不保留学生身份信息。"""

    total: int
    signed: int
    unsigned: int
    unknown: int
    status_counts: dict[str, int]

    @property
    def percent(self) -> float | None:
        """当前已签到占比（0~100）；无法确定分母时返回 None。"""
        if self.total <= 0:
            return None
        return self.signed * 100.0 / self.total


@dataclass(frozen=True)
class RollcallItem:
    """单次签到活动的合并视图。"""

    id: str
    course_id: str | None = None
    course_name: str | None = None
    kind: AttendanceKind = AttendanceKind.UNKNOWN
    activity_status: str | None = None
    personal_status: str | None = None
    is_expired: bool | None = None
    number_code: str | None = None
    started_at: str | None = None
    end_time: str | None = None
    summary: AttendanceSummary | None = None

    @property
    def is_answered(self) -> bool:
        """当前账号是否已被服务器确认完成签到。"""
        return (self.personal_status or "") in SIGNED_STATUSES

    def has_ended(self, now: datetime | None = None) -> bool:
        """判断签到活动是否已结束。"""
        if self.is_expired is True:
            return True
        if (self.activity_status or "").lower() in ENDED_ACTIVITY_STATUSES:
            return True
        parsed_end = parse_rollcall_time(self.end_time)
        if parsed_end is not None:
            current = now if now is not None else datetime.now(timezone.utc)
            if current.tzinfo is None:
                current = current.replace(tzinfo=SCHOOL_TIMEZONE)
            if parsed_end <= current:
                return True
        return False

    def is_active(self, now: datetime | None = None) -> bool:
        """判断签到活动是否仍在进行中。"""
        if self.has_ended(now):
            return False
        if (self.activity_status or "").lower() in ACTIVE_ACTIVITY_STATUSES:
            return True
        return self.is_expired is False

    def can_submit(self, now: datetime | None = None) -> bool:
        """是否满足活动进行中、本人未签且为受支持类型。"""
        return (
            self.is_active(now)
            and not self.is_answered
            and self.kind in (AttendanceKind.NUMBER, AttendanceKind.RADAR)
        )

    def merge(self, other: RollcallItem) -> RollcallItem:
        """将新查询到的详情字段合并到当前条目，保留已确认的课程与类型信息。"""
        if self.id != other.id:
            return self
        kind = other.kind if other.kind != AttendanceKind.UNKNOWN else self.kind
        code = other.number_code if other.number_code else self.number_code
        return RollcallItem(
            id=self.id,
            course_id=other.course_id or self.course_id,
            course_name=other.course_name or self.course_name,
            kind=kind,
            activity_status=other.activity_status or self.activity_status,
            personal_status=(
                other.personal_status
                if other.personal_status is not None
                else self.personal_status
            ),
            is_expired=(
                other.is_expired if other.is_expired is not None else self.is_expired
            ),
            number_code=code,
            started_at=other.started_at or self.started_at,
            end_time=other.end_time or self.end_time,
            summary=other.summary if other.summary is not None else self.summary,
        )


def scalar_id(value: Any) -> str:
    """将整数或非空字符串 ID 规范为字符串，保留前导零并拒绝 bool。"""
    if isinstance(value, bool) or value is None:
        return ""
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return value.strip()
    return ""


def parse_rollcall_time(value: Any) -> datetime | None:
    """解析时间字符串（兼容 Python 3.9，无时区时按北京时间 UTC+8 处理）。"""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None

    normalized = text
    match = _ISO_FRAC_RE.match(text)
    if match:
        head, frac, offset = match.groups()
        frac_part = ""
        if frac is not None:
            frac_part = "." + (frac + "000000")[:6]
        offset_part = ""
        if offset:
            if offset == "Z":
                offset_part = "+00:00"
            elif ":" not in offset and len(offset) == 5:
                offset_part = f"{offset[:3]}:{offset[3:]}"
            else:
                offset_part = offset
        normalized = f"{head}{frac_part}{offset_part}"
    elif text.endswith("Z"):
        normalized = text[:-1] + "+00:00"

    parsed: datetime | None = None
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d"):
            try:
                parsed = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue

    if parsed is None:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=SCHOOL_TIMEZONE)
    return parsed


def utc_date_of(started_at: str | None) -> str | None:
    """将发起时间转换为 timetable_rollcalls 接口使用的 UTC 日期。"""
    dt = parse_rollcall_time(started_at)
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).date().isoformat()


def summarize_attendance(record: Any) -> AttendanceSummary | None:
    """按学生去重统计已签到/未签到人数；名单缺失或畸形时返回 None。"""
    if not isinstance(record, dict):
        return None
    students = record.get("student_rollcalls")
    if not isinstance(students, list) or any(
        not isinstance(row, dict) for row in students
    ):
        return None

    states: dict[tuple[str, Any], set[str]] = {}
    for index, student in enumerate(students):
        identity: tuple[str, Any] | None = None
        for field in ("student_id", "id"):
            id_text = scalar_id(student.get(field))
            if id_text:
                identity = (field, id_text)
                break
        if identity is None:
            identity = ("row", index)

        raw_status = student.get("status")
        if raw_status is None:
            raw_status = student.get("rollcall_status")
        status = (
            raw_status.strip().lower()
            if isinstance(raw_status, str) and raw_status.strip()
            else "unknown"
        )
        states.setdefault(identity, set()).add(status)

    signed = 0
    unsigned = 0
    unknown = 0
    status_counts: dict[str, int] = {}
    for statuses in states.values():
        status = next(iter(statuses)) if len(statuses) == 1 else "conflict"
        if status in SIGNED_STATUSES:
            signed += 1
        elif status == "absent":
            unsigned += 1
        else:
            unknown += 1
        status_counts[status] = status_counts.get(status, 0) + 1

    return AttendanceSummary(
        total=len(states),
        signed=signed,
        unsigned=unsigned,
        unknown=unknown,
        status_counts=dict(sorted(status_counts.items())),
    )


def _recognized_personal_status(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower()
    if normalized in PERSONAL_STATUSES:
        return normalized
    return None


def extract_personal_status(record: dict[str, Any], student_id: str) -> str | None:
    """仅从 student_rollcalls 中匹配本人 student_id 的记录提取本人签到状态。"""
    target_id = scalar_id(student_id)
    if not target_id:
        return None
    students = record.get("student_rollcalls")
    if not isinstance(students, list):
        return None

    matched: list[str | None] = []
    for row in students:
        if not isinstance(row, dict):
            continue
        if scalar_id(row.get("student_id")) != target_id:
            continue
        status = _recognized_personal_status(row.get("status"))
        if status is None:
            status = _recognized_personal_status(row.get("rollcall_status"))
        matched.append(status)

    if not matched:
        return None
    first = matched[0]
    if first is not None and all(item == first for item in matched):
        return first
    return None


def find_number_code(data: Any, max_depth: int = 10) -> str | None:
    """提取数字签到码，保留前导零并兼容嵌套响应结构。"""
    def _walk(node: Any, depth: int) -> str | None:
        if depth > max_depth:
            return None
        if isinstance(node, dict):
            code = node.get("number_code")
            if code is not None and not isinstance(code, bool):
                text = str(code).strip()
                if text:
                    return text
            for value in node.values():
                found = _walk(value, depth + 1)
                if found is not None:
                    return found
        elif isinstance(node, list):
            for item in node:
                found = _walk(item, depth + 1)
                if found is not None:
                    return found
        return None

    return _walk(data, 0)


def parse_rollcall_item(
    raw: dict[str, Any],
    *,
    student_id: str | None = None,
    from_active_api: bool = False,
) -> RollcallItem:
    """解析签到条目，严格区分活动状态与当前学生的个人签到状态。"""
    item_id = scalar_id(raw.get("id")) or scalar_id(raw.get("rollcall_id"))
    if not item_id:
        raise ApiError("签到数据缺少有效签到编号")

    course_obj = raw.get("course") if isinstance(raw.get("course"), dict) else {}
    course_id = scalar_id(raw.get("course_id")) or scalar_id(course_obj.get("id")) or None

    raw_name = (
        raw.get("course_title")
        or course_obj.get("display_name")
        or course_obj.get("name")
    )
    course_name = (
        raw_name.strip()
        if isinstance(raw_name, str) and raw_name.strip()
        else None
    )

    is_radar = raw.get("is_radar")
    is_number = raw.get("is_number")
    number_code = find_number_code(raw)

    if is_radar is True:
        kind = AttendanceKind.RADAR
    elif is_number is True:
        kind = AttendanceKind.NUMBER
    elif is_radar is False and is_number is False:
        kind = AttendanceKind.OTHER
    elif number_code is not None:
        kind = AttendanceKind.NUMBER
    else:
        kind = AttendanceKind.UNKNOWN

    top_status_raw = raw.get("status")
    top_status = (
        top_status_raw.strip().lower()
        if isinstance(top_status_raw, str) and top_status_raw.strip()
        else None
    )
    rollcall_status_raw = raw.get("rollcall_status")
    rollcall_status = (
        rollcall_status_raw.strip().lower()
        if isinstance(rollcall_status_raw, str) and rollcall_status_raw.strip()
        else None
    )

    if from_active_api:
        activity_status = rollcall_status or (
            top_status if top_status in ALL_ACTIVITY_STATUSES else None
        )
        personal_status = top_status if top_status in PERSONAL_STATUSES else None
        if personal_status is None and student_id:
            personal_status = extract_personal_status(raw, student_id)
    else:
        activity_status = rollcall_status or (
            top_status if top_status not in PERSONAL_STATUSES else None
        )
        personal_status = (
            extract_personal_status(raw, student_id) if student_id else None
        )

    is_expired = raw.get("is_expired")
    expired_flag = is_expired if isinstance(is_expired, bool) else None

    started_raw = raw.get("rollcall_time") or raw.get("created_at")
    started_at = (
        started_raw.strip()
        if isinstance(started_raw, str) and started_raw.strip()
        else None
    )
    end_raw = raw.get("end_time")
    end_time = (
        end_raw.strip()
        if isinstance(end_raw, str) and end_raw.strip()
        else None
    )

    return RollcallItem(
        id=item_id,
        course_id=course_id,
        course_name=course_name,
        kind=kind,
        activity_status=activity_status,
        personal_status=personal_status,
        is_expired=expired_flag,
        number_code=number_code,
        started_at=started_at,
        end_time=end_time,
        summary=summarize_attendance(raw),
    )


def meets_threshold(
    summary: AttendanceSummary | None,
    threshold_percent: float,
) -> bool:
    """使用十进制精确判断已签到人数比例是否达到 B%。"""
    try:
        threshold = Decimal(str(threshold_percent))
    except InvalidOperation:
        return False
    if not threshold.is_finite():
        return False
    if threshold <= 0:
        return True
    if summary is None or summary.total <= 0:
        return False
    return Decimal(summary.signed) * Decimal(100) >= threshold * Decimal(summary.total)
