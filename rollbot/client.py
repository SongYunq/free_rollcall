"""纯标准库畅课（Tronclass）HTTP 客户端，支持查询与数字/雷达签到提交。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import Enum
import http.cookiejar
import json
import re
import socket
import time
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request
import uuid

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
    parse_rollcall_item,
    parse_rollcall_time,
    scalar_id,
    utc_date_of,
)
from .radar import submit_radar


__all__ = [
    "ApiError",
    "RollbotError",
    "SessionExpiredError",
    "SubmissionOutcome",
    "SubmissionRejectedError",
    "SubmissionResult",
    "TronclassClient",
    "UncertainSubmissionError",
]


BASE_URL = "https://lnt.xmu.edu.cn"
MAX_RESPONSE_BYTES = 32 * 1024 * 1024
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/147.0.0.0 Safari/537.36"
)


class SubmissionOutcome(Enum):
    """单次签到提交结果状态。"""

    CONFIRMED_SUCCESS = "confirmed_success"
    UNCERTAIN = "uncertain"
    FAILED = "failed"


@dataclass(frozen=True)
class SubmissionResult:
    """签到提交返回结果。"""

    outcome: SubmissionOutcome
    message: str
    code: str | None = None
    detail: RollcallItem | None = None


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """禁止跟随 3xx 重定向，使会话过期能被准确捕获为 SessionExpiredError。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _is_loopback_host(hostname: str | None) -> bool:
    return (hostname or "").lower() in ("127.0.0.1", "localhost", "::1")


def _validate_positive_id(value: str, label: str) -> str:
    if (
        not isinstance(value, str)
        or not re.fullmatch(r"[0-9]+", value)
        or not any(ch != "0" for ch in value)
    ):
        raise ApiError(f"{label}格式有误")
    return value


def _validate_date(value: str) -> date:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ApiError("查询日期有误，请使用 YYYY-MM-DD 格式")
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise ApiError("查询日期有误，请使用 YYYY-MM-DD 格式") from None
    if parsed.isoformat() != value:
        raise ApiError("查询日期有误，请使用 YYYY-MM-DD 格式")
    return parsed


def _is_html_response(raw: bytes) -> bool:
    head = raw[:256].lstrip().lower()
    return head.startswith(b"<!doctype") or head.startswith(b"<html")


def _query_rows(data: Any, key: str, subject: str) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    container = data
    if isinstance(data, dict) and key not in data and isinstance(data.get("data"), dict):
        container = data["data"]

    if isinstance(container, list):
        rows = container
        meta = None
    elif isinstance(container, dict):
        rows = container.get(key, container.get("data"))
        meta = container
    else:
        rows = None
        meta = None

    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ApiError(f"{subject}查询返回的数据格式有误")
    return rows, meta


def _courses_have_more(
    data: Any,
    container: dict[str, Any] | None,
    page: int,
    page_size: int,
    row_count: int,
) -> bool:
    for key in ("has_more", "pages", "total"):
        value = container.get(key) if isinstance(container, dict) else None
        if value is None and isinstance(data, dict):
            value = data.get(key)
        if value is None:
            continue
        if key == "has_more":
            if not isinstance(value, bool):
                raise ApiError("课程列表查询返回的分页信息有误")
            return value
        if isinstance(value, bool) or not re.fullmatch(r"[0-9]+", str(value)):
            raise ApiError("课程列表查询返回的分页信息有误")
        num = int(str(value))
        return page < num if key == "pages" else page * page_size < num
    return row_count >= page_size


class TronclassClient:
    """面向轮询机器人的畅课 HTTP 客户端，共享 CookieJar。"""

    def __init__(
        self,
        base_url: str = BASE_URL,
        *,
        timeout: float = 15.0,
        cookie_jar: http.cookiejar.CookieJar | None = None,
        opener: urllib.request.OpenerDirector | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        parsed = urllib.parse.urlparse(base_url.rstrip("/"))
        if parsed.scheme not in ("http", "https") or not parsed.netloc or parsed.username or parsed.password:
            raise ApiError("学校服务地址配置有误")
        self.base_url = f"{parsed.scheme}://{parsed.netloc}{parsed.path}".rstrip("/")
        self._host = (parsed.hostname or "").lower()
        self._scheme = parsed.scheme
        self.timeout = float(timeout)
        self._sleep = sleep
        self._cookie_jar = cookie_jar if cookie_jar is not None else http.cookiejar.CookieJar()
        if opener is not None:
            self._opener = opener
        else:
            handlers: list[urllib.request.BaseHandler] = []
            if _is_loopback_host(self._host):
                handlers.append(urllib.request.ProxyHandler({}))
            handlers.append(urllib.request.HTTPCookieProcessor(self._cookie_jar))
            handlers.append(_NoRedirectHandler())
            self._opener = urllib.request.build_opener(*handlers)

    def set_cookies(self, cookies: list[dict[str, Any]]) -> None:
        """将浏览器导出的学校站点 Cookie 写入共享 CookieJar，忽略其他域 Cookie。"""
        for item in cookies:
            if not isinstance(item, dict):
                continue
            name = item.get("name")
            value = item.get("value")
            if not isinstance(name, str) or not name or not isinstance(value, str):
                continue
            raw_domain = str(item.get("domain") or "").strip()
            clean_domain = raw_domain.lstrip(".").lower()
            if clean_domain and self._host != clean_domain and not self._host.endswith("." + clean_domain):
                continue
            domain = raw_domain or self._host
            path = str(item.get("path") or "/")
            expires = item.get("expires")
            expires_int = int(expires) if isinstance(expires, (int, float)) and expires > 0 else None
            cookie = http.cookiejar.Cookie(
                version=0,
                name=name,
                value=value,
                port=None,
                port_specified=False,
                domain=domain,
                domain_specified=bool(raw_domain),
                domain_initial_dot=domain.startswith("."),
                path=path,
                path_specified=True,
                secure=bool(item.get("secure", False)) and self._scheme == "https",
                expires=expires_int,
                discard=expires_int is None,
                comment=None,
                comment_url=None,
                rest={"HttpOnly": None} if item.get("httpOnly") else {},
                rfc2109=False,
            )
            self._cookie_jar.set_cookie(cookie)

    def _send_raw(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, str] | None = None,
        payload: dict[str, Any] | None = None,
        radar_headers: bool = False,
    ) -> tuple[int, bytes]:
        if not path.startswith("/"):
            raise ApiError("请求路径配置有误")
        url = f"{self.base_url}{path}"
        if query:
            url = f"{url}?{urllib.parse.urlencode(query)}"

        headers = {
            "Accept-Language": "zh-CN,zh;q=0.9",
            "User-Agent": USER_AGENT,
            "Accept": (
                "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
                if radar_headers
                else "application/json, text/plain, */*"
            ),
            "Referer": (
                "https://ids.xmu.edu.cn/authserver/login"
                if radar_headers
                else f"{self.base_url}/user/index"
            ),
        }
        body: bytes | None = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload).encode("utf-8")

        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            resp = self._opener.open(req, timeout=self.timeout)
        except urllib.error.HTTPError as err:
            try:
                raw = err.read(MAX_RESPONSE_BYTES + 1)
                status = err.code
            finally:
                err.close()
            if len(raw) > MAX_RESPONSE_BYTES:
                raise ApiError("学校服务返回的数据过大") from None
            return status, raw
        except (urllib.error.URLError, TimeoutError, socket.timeout, OSError) as err:
            raise _TransportError(err) from None

        try:
            raw = resp.read(MAX_RESPONSE_BYTES + 1)
            status = resp.getcode()
        finally:
            resp.close()
        if len(raw) > MAX_RESPONSE_BYTES:
            raise ApiError("学校服务返回的数据过大")
        return status, raw

    def _read_json(
        self,
        method: str,
        path: str,
        subject: str,
        *,
        query: dict[str, str] | None = None,
        payload: dict[str, Any] | None = None,
    ) -> Any:
        try:
            status, raw = self._send_raw(method, path, query=query, payload=payload)
        except _TransportError as err:
            if isinstance(err.inner, (TimeoutError, socket.timeout)):
                raise ApiError(f"{subject}查询超时，请稍后重试") from None
            raise ApiError(f"{subject}查询失败，请检查网络后重试") from None

        if status == 401 or 300 <= status < 400:
            raise SessionExpiredError(f"{subject}查询：登录已失效，请重新登录后重试")
        if status == 403:
            raise ApiError(f"无权查询{subject}，请确认账号权限")
        if status != 200:
            raise ApiError(f"{subject}查询失败，服务返回状态码 {status}")
        if _is_html_response(raw):
            raise SessionExpiredError(f"{subject}查询：登录已失效，请重新登录后重试")

        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise ApiError(f"{subject}查询返回的数据无法解析，请稍后重试") from None

    def _put_json(
        self,
        path: str,
        payload: dict[str, Any],
        *,
        radar_headers: bool = False,
    ) -> tuple[int, Any]:
        try:
            status, raw = self._send_raw(
                "PUT", path, payload=payload, radar_headers=radar_headers
            )
        except _TransportError:
            raise UncertainSubmissionError("提交连接中断或超时，结果待确认，请先核对签到状态") from None

        if status in (401, 403) or 300 <= status < 400:
            raise SessionExpiredError("登录已失效，请重新登录后重试")
        if _is_html_response(raw):
            raise SessionExpiredError("登录已失效，请重新登录后重试")
        if status == 408 or status >= 500:
            raise UncertainSubmissionError(f"学校服务响应异常（{status}），签到结果待确认")

        stripped = raw.strip()
        if not stripped:
            return status, None
        try:
            return status, json.loads(stripped.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return status, None

    def get_profile(self) -> Profile:
        """读取 /api/profile 并核验基础身份字段。"""
        data = self._read_json("GET", "/api/profile", "账号信息")
        if not isinstance(data, dict):
            raise ApiError("账号信息查询返回的数据格式有误")
        profile_id = scalar_id(data.get("id"))
        account = scalar_id(data.get("user_no"))
        if not profile_id or not account:
            raise ApiError("账号信息查询返回的数据格式有误")
        name_raw = data.get("name")
        name = name_raw.strip() if isinstance(name_raw, str) and name_raw.strip() else account
        email_raw = data.get("email")
        email = email_raw.strip() if isinstance(email_raw, str) else ""
        return Profile(id=profile_id, account=account, name=name, email=email)

    def get_courses(self) -> list[Course]:
        """读取当前学期与全部本学期课程（分页并按课程 ID 去重）。"""
        term = self._read_json("GET", "/api/current-semester-info", "当前学期")
        if not isinstance(term, dict):
            raise ApiError("当前学期查询返回的数据格式有误")
        semester = term.get("semester") if isinstance(term.get("semester"), dict) else {}
        year = term.get("academic_year") if isinstance(term.get("academic_year"), dict) else {}
        semester_id = scalar_id(semester.get("id"))
        year_id = scalar_id(year.get("id"))
        if not semester_id or not year_id:
            raise ApiError("未能获取当前学期，请稍后重试")

        base_payload = {
            "conditions": {
                "semester_id": [semester_id],
                "academic_year_id": [year_id],
                "keyword": "",
                "classify_type": "recently_started",
                "display_studio_list": False,
            },
            "fields": "id,name,display_name",
            "page_size": 30,
            "showScorePassedStatus": False,
        }
        seen: set[str] = set()
        courses: list[Course] = []
        for page in range(1, 101):
            payload = {**base_payload, "page": page}
            data = self._read_json("POST", "/api/my-courses", "课程列表", payload=payload)
            rows, meta = _query_rows(data, "courses", "课程列表")
            added = 0
            for row in rows:
                cid = scalar_id(row.get("id"))
                if not cid:
                    raise ApiError("课程列表查询返回的课程编号有误")
                if cid in seen:
                    continue
                seen.add(cid)
                raw_name = row.get("display_name") or row.get("name")
                name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else "未命名课程"
                courses.append(Course(id=cid, name=name))
                added += 1
            more = _courses_have_more(data, meta, page, 30, len(rows))
            if rows and added == 0:
                raise ApiError("课程列表分页返回了重复数据，无法确认完整课程列表")
            if not more:
                return courses
            if not rows:
                raise ApiError("课程列表分页数据不完整，请稍后重试")
        raise ApiError("课程列表分页数量异常，请稍后重试")

    def get_active_rollcalls(self, student_id: str) -> list[RollcallItem]:
        """轮询 /api/radar/rollcalls 获取当前进行中或待处理的签到列表。"""
        data = self._read_json("GET", "/api/radar/rollcalls", "待处理签到")
        if isinstance(data, dict):
            rows = data.get("rollcalls")
        elif isinstance(data, list):
            rows = data
        else:
            rows = None
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ApiError("待处理签到查询返回的数据格式有误")
        return [
            parse_rollcall_item(row, student_id=student_id, from_active_api=True)
            for row in rows
        ]

    def get_timetable_rollcalls(self, course_id: str, utc_date: str) -> list[dict[str, Any]]:
        """按课程 ID 和 UTC 日期查询 /api/timetable_rollcalls。"""
        cid = _validate_positive_id(course_id, "课程编号")
        _validate_date(utc_date)
        data = self._read_json(
            "GET",
            "/api/timetable_rollcalls",
            "签到详情",
            query={"course_ids": cid, "rollcall_date": utc_date},
        )
        if not isinstance(data, dict) or not isinstance(data.get("rollcalls"), list):
            raise ApiError("签到详情查询返回的数据格式有误")
        records: list[dict[str, Any]] = []
        for row in data["rollcalls"]:
            if not isinstance(row, dict):
                raise ApiError("签到详情查询返回的数据格式有误")
            course_obj = row.get("course") if isinstance(row.get("course"), dict) else {}
            returned_cid = scalar_id(course_obj.get("id")) or scalar_id(row.get("course_id"))
            if returned_cid and returned_cid != cid:
                continue
            records.append(row)
        return records

    def get_daily_rollcalls(self, course_id: str, beijing_date: str) -> list[dict[str, Any]]:
        """按北京时间一整天查询，合并相邻两个 UTC 日期的结果并去重。"""
        cid = _validate_positive_id(course_id, "课程编号")
        local_day = _validate_date(beijing_date)
        utc_days = ((local_day - timedelta(days=1)).isoformat(), local_day.isoformat())
        records: list[dict[str, Any]] = []
        seen: set[str] = set()
        for utc_day in utc_days:
            for row in self.get_timetable_rollcalls(cid, utc_day):
                started_at = parse_rollcall_time(row.get("rollcall_time") or row.get("created_at"))
                if started_at is None or started_at.astimezone(SCHOOL_TIMEZONE).date() != local_day:
                    continue
                rid = scalar_id(row.get("id")) or scalar_id(row.get("rollcall_id"))
                if not rid:
                    raise ApiError("签到详情查询返回的签到编号有误")
                if rid not in seen:
                    seen.add(rid)
                    records.append(row)
        return records

    def get_student_rollcalls(self, rollcall_id: str) -> dict[str, Any]:
        """读取 /api/rollcall/{id}/student_rollcalls（用于补全班级名单与签到码）。"""
        rid = _validate_positive_id(rollcall_id, "签到编号")
        data = self._read_json("GET", f"/api/rollcall/{rid}/student_rollcalls", "签到名单")
        if not isinstance(data, dict):
            raise ApiError("签到名单查询返回的数据格式有误")
        return data

    def _parse_student_rollcalls_detail(
        self,
        rollcall_id: str,
        raw: dict[str, Any],
        student_id: str,
    ) -> RollcallItem:
        # 实测 /api/rollcall/{id}/student_rollcalls 响应根对象可能省略 id/rollcall_id
        enriched = raw if (scalar_id(raw.get("id")) or scalar_id(raw.get("rollcall_id"))) else {
            "id": rollcall_id,
            **raw,
        }
        return parse_rollcall_item(enriched, student_id=student_id, from_active_api=False)

    def fetch_rollcall_detail(
        self,
        item: RollcallItem,
        student_id: str,
        now: datetime | None = None,
    ) -> RollcallItem:
        """查询并合并签到详情（优先 timetable_rollcalls，未命中或无名单时回退 student_rollcalls）。"""
        current_now = now if now is not None else datetime.now(SCHOOL_TIMEZONE)
        if current_now.tzinfo is None:
            current_now = current_now.replace(tzinfo=SCHOOL_TIMEZONE)

        current = item
        timetable_matched = False

        if current.course_id:
            utc_date = utc_date_of(current.started_at)
            try:
                if utc_date is not None:
                    rows = self.get_timetable_rollcalls(current.course_id, utc_date)
                else:
                    beijing_day = current_now.astimezone(SCHOOL_TIMEZONE).date().isoformat()
                    rows = self.get_daily_rollcalls(current.course_id, beijing_day)
            except SessionExpiredError:
                raise
            except ApiError:
                rows = []

            for row in rows:
                rid = scalar_id(row.get("id")) or scalar_id(row.get("rollcall_id"))
                if rid == current.id:
                    parsed = parse_rollcall_item(row, student_id=student_id, from_active_api=False)
                    current = current.merge(parsed)
                    timetable_matched = True
                    break

        needs_fallback = (
            not timetable_matched
            or current.summary is None
            or (current.kind == AttendanceKind.NUMBER and not current.number_code)
        )
        if needs_fallback:
            raw_detail = self.get_student_rollcalls(current.id)
            parsed_detail = self._parse_student_rollcalls_detail(
                current.id, raw_detail, student_id
            )
            current = current.merge(parsed_detail)

        return current

    def submit_number_rollcall(
        self,
        item: RollcallItem,
        student_id: str,
        now: datetime | None = None,
    ) -> SubmissionResult:
        """提交数字签到码并只读回查确认本人状态（永不自动重复提交 PUT）。"""
        rid = _validate_positive_id(item.id, "签到编号")
        code = (item.number_code or "").strip()
        if not code:
            raise SubmissionRejectedError("未获取到数字签到码，无法提交")

        status, data = self._put_json(
            f"/api/rollcall/{rid}/answer_number_rollcall",
            {"deviceId": str(uuid.uuid4()), "numberCode": code},
            radar_headers=False,
        )
        if status != 200:
            raise SubmissionRejectedError(f"数字签到未通过（状态码 {status}）")
        if isinstance(data, dict) and data.get("success") is False:
            raise SubmissionRejectedError("学校未接受本次数字签到")

        last_detail: RollcallItem | None = None
        for attempt in range(2):
            if attempt > 0:
                self._sleep(0.8)
            try:
                refreshed = self.fetch_rollcall_detail(item, student_id, now)
                last_detail = refreshed
                if refreshed.is_answered:
                    return SubmissionResult(
                        outcome=SubmissionOutcome.CONFIRMED_SUCCESS,
                        message=f"数字签到成功（签到码 {code}）",
                        code=code,
                        detail=refreshed,
                    )
            except RollbotError:
                # PUT 已返回 200，回查异常只能标记为待确认，绝不能重发 PUT
                continue

        return SubmissionResult(
            outcome=SubmissionOutcome.UNCERTAIN,
            message=f"数字签到已提交（签到码 {code}），暂未确认本人签到状态，请稍后核对",
            code=code,
            detail=last_detail,
        )

    def submit_radar_rollcall(self, item: RollcallItem) -> SubmissionResult:
        """提交雷达签到。"""
        rid = _validate_positive_id(item.id, "签到编号")
        ok, message = submit_radar(
            lambda path, payload: self._put_json(path, payload, radar_headers=True),
            rid,
        )
        return SubmissionResult(
            outcome=(
                SubmissionOutcome.CONFIRMED_SUCCESS if ok else SubmissionOutcome.FAILED
            ),
            message=message,
        )


class _TransportError(Exception):
    """内部传输层错误包装，避免暴露底层 URL 与请求细节。"""

    def __init__(self, inner: Exception) -> None:
        super().__init__(str(inner))
        self.inner = inner
