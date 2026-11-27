"""rollbot 全模块离线单元测试套件（纯标准库，不读取真实账号、不访问学校服务）。"""

from __future__ import annotations

import base64
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from email.message import Message
import hashlib
import http.cookiejar
import io
import json
import os
from pathlib import Path
import struct
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.parse
import urllib.request
import urllib.response

from rollbot import __version__
from rollbot.auth import (
    AuthError,
    AuthSession,
    LoopbackWebSocket,
    authenticate_with_driver,
)
from rollbot.cli import main as cli_main
from rollbot.client import (
    SubmissionOutcome,
    SubmissionResult,
    TronclassClient,
    _NoRedirectHandler,
)
from rollbot.engine import BotConfig, RollBotEngine, TrackState
from rollbot.models import (
    ApiError,
    AttendanceKind,
    AttendanceSummary,
    Course,
    Profile,
    RollbotError,
    RollcallItem,
    SCHOOL_TIMEZONE,
    SessionExpiredError,
    UncertainSubmissionError,
    meets_threshold,
    parse_rollcall_item,
    parse_rollcall_time,
    summarize_attendance,
    utc_date_of,
)
from rollbot.radar import (
    Coordinate,
    FIRST_POINT,
    SECOND_POINT,
    solve_candidates,
    submit_radar,
)
from rollbot.store import (
    Account,
    AccountConfigError,
    MAX_ACCOUNT_FILE_BYTES,
    load_account,
    resolve_account_path,
)


_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class AccountStoreTests(unittest.TestCase):
    def test_resolve_account_path_defaults_to_base_file_dir_or_config_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            base_file = Path(tmp) / "rollbot.py"
            self.assertEqual(
                resolve_account_path(None, base_file=base_file),
                (Path(tmp) / "account.json").resolve(),
            )
            custom_dir = Path(tmp) / "accounts"
            self.assertEqual(
                resolve_account_path(str(custom_dir), base_file=base_file),
                (custom_dir / "account.json").resolve(),
            )

    def test_missing_file_creates_template_without_overwriting_existing(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nested" / "account.json"
            with self.assertRaises(AccountConfigError) as ctx:
                load_account(path)
            self.assertIn(str(path), str(ctx.exception))
            self.assertTrue(path.is_file())
            self.assertEqual(
                json.loads(path.read_text(encoding="utf-8")),
                {"username": "", "password": ""},
            )

            # 已有空文件不应被覆盖，再次读取仍提示填写
            path.write_text('{"username": "", "password": "", "note": "keep"}\n', encoding="utf-8")
            with self.assertRaises(AccountConfigError):
                load_account(path)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["note"], "keep")

    def test_valid_account_strips_username_and_preserves_password_spaces(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "account.json"
            path.write_text(
                json.dumps({"username": "  20260001  ", "password": " p@ss word "}),
                encoding="utf-8",
            )
            account = load_account(path)
            self.assertEqual(account, Account(username="20260001", password=" p@ss word "))

    def test_invalid_or_oversized_files_fail_without_leaking_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            cases = [
                ("bad.json", "{not-json"),
                ("array.json", "[]"),
                ("types.json", '{"username": 123, "password": "secret-password"}'),
                ("empty.json", '{"username": "  ", "password": "secret-password"}'),
                ("large.json", "x" * (MAX_ACCOUNT_FILE_BYTES + 10)),
            ]
            for name, content in cases:
                with self.subTest(case=name):
                    path = Path(tmp) / name
                    path.write_text(content, encoding="utf-8")
                    with self.assertRaises(AccountConfigError) as ctx:
                        load_account(path)
                    self.assertNotIn("secret-password", str(ctx.exception))


class ModelAndThresholdTests(unittest.TestCase):
    def test_activity_statuses_cover_in_progress_and_active_and_ended(self):
        now = datetime(2026, 10, 15, 10, 20, 0, tzinfo=SCHOOL_TIMEZONE)
        for status in ("in_progress", "active", "ongoing"):
            item = parse_rollcall_item(
                {"id": 1, "status": status, "is_number": True, "is_expired": False},
                student_id="42",
            )
            self.assertTrue(item.is_active(now))
            self.assertFalse(item.has_ended(now))
            self.assertTrue(item.can_submit(now))

        for status in ("finished", "ended", "closed"):
            item = parse_rollcall_item(
                {"id": 2, "status": status, "is_number": True, "is_expired": False},
                student_id="42",
            )
            self.assertFalse(item.is_active(now))
            self.assertTrue(item.has_ended(now))
            self.assertFalse(item.can_submit(now))

        expired_by_time = parse_rollcall_item(
            {
                "id": 3,
                "status": "in_progress",
                "is_number": True,
                "is_expired": False,
                "end_time": "2026-10-15T02:19:59Z",  # 北京时间 10:19:59
            },
            student_id="42",
        )
        self.assertTrue(expired_by_time.has_ended(now))
        self.assertFalse(expired_by_time.can_submit(now))

    def test_summarize_attendance_deduplicates_and_hides_student_identities(self):
        record = {
            "student_rollcalls": [
                {"student_id": 1, "name": "隐匿甲", "status": "on_call"},
                {"student_id": "1", "name": "隐匿甲", "status": "on_call"},
                {"student_id": 2, "status": "present"},
                {"student_id": 2, "status": "absent"},
                {"id": 90, "status": "late"},
                {"id": "90", "status": "late"},
                {"student_id": 3, "status": None, "rollcall_status": "on_call_fine"},
                {"student_id": 4, "status": "absent"},
                {"status": "leave"},
            ]
        }
        summary = summarize_attendance(record)
        assert summary is not None
        self.assertEqual(summary.total, 6)
        self.assertEqual(summary.signed, 3)  # id=1, record=90, id=3
        self.assertEqual(summary.unsigned, 1)  # id=4
        self.assertEqual(summary.unknown, 2)  # conflict(id=2) + leave
        self.assertEqual(
            summary.status_counts,
            {"absent": 1, "conflict": 1, "late": 1, "leave": 1, "on_call": 1, "on_call_fine": 1},
        )
        self.assertNotIn("隐匿甲", str(summary))
        self.assertIsNone(summarize_attendance({}))
        self.assertIsNone(summarize_attendance({"student_rollcalls": [None]}))
        empty = summarize_attendance({"student_rollcalls": []})
        assert empty is not None
        self.assertEqual(empty.total, 0)
        self.assertIsNone(empty.percent)

    def test_meets_threshold_uses_exact_decimal_math(self):
        # 经典 IEEE 754 浮点坑：29 / 100 * 100.0 == 28.999999999999996
        s29 = AttendanceSummary(total=100, signed=29, unsigned=71, unknown=0, status_counts={})
        self.assertTrue(meets_threshold(s29, 29))
        self.assertFalse(meets_threshold(s29, 29.01))

        s_third = AttendanceSummary(total=3, signed=1, unsigned=2, unknown=0, status_counts={})
        self.assertTrue(meets_threshold(s_third, 33.33))
        self.assertFalse(meets_threshold(s_third, 33.34))

        # B=0 时即使没有名单也可触发；B>0 且无名单或 total=0 时保守拦截
        self.assertTrue(meets_threshold(None, 0))
        self.assertFalse(meets_threshold(None, 1))
        zero_total = AttendanceSummary(total=0, signed=0, unsigned=0, unknown=0, status_counts={})
        self.assertTrue(meets_threshold(zero_total, 0))
        self.assertFalse(meets_threshold(zero_total, 0.1))
        self.assertFalse(meets_threshold(s29, float("nan")))

    def test_personal_status_never_confuses_top_level_activity_status_and_keeps_leading_zero_code(self):
        # timetable 接口顶层 status="in_progress" 只是活动状态，不能当成本人已签
        timetable_row = {
            "id": 455688,
            "rollcall_id": None,
            "course": {"id": 112820, "name": "软件工程导论"},
            "status": "in_progress",
            "is_number": True,
            "is_radar": False,
            "number_code": "0012",
            "rollcall_time": "2026-10-15T02:10:10Z",
            "student_rollcalls": [
                {"student_id": 8, "status": "on_call"},
                {"student_id": 9, "status": "absent"},
            ],
        }
        item = parse_rollcall_item(timetable_row, student_id="9", from_active_api=False)
        self.assertEqual(item.id, "455688")
        self.assertEqual(item.course_id, "112820")
        self.assertEqual(item.number_code, "0012")
        self.assertEqual(item.kind, AttendanceKind.NUMBER)
        self.assertEqual(item.activity_status, "in_progress")
        self.assertEqual(item.personal_status, "absent")
        self.assertFalse(item.is_answered)

        # /api/radar/rollcalls 中两者均为 True 时雷达优先
        active_row = {
            "rollcall_id": 9001,
            "course_title": "高等数学",
            "is_number": True,
            "is_radar": True,
            "is_expired": False,
            "rollcall_status": "in_progress",
            "status": "on_call_fine",
        }
        active_item = parse_rollcall_item(active_row, student_id="9", from_active_api=True)
        self.assertEqual(active_item.kind, AttendanceKind.RADAR)
        self.assertTrue(active_item.is_answered)

    def test_python39_time_parsing_and_utc_date_boundary(self):
        # 北京时间早上 07:56，对应 UTC 前一天
        dt = parse_rollcall_time("2026-10-15T07:56:23.12+0800")
        assert dt is not None
        self.assertEqual(dt.astimezone(timezone.utc).date().isoformat(), "2026-10-14")
        self.assertEqual(utc_date_of("2026-10-15 07:56:23"), "2026-10-14")
        self.assertEqual(utc_date_of("2026-10-14T23:56:23Z"), "2026-10-14")


class RadarTests(unittest.TestCase):
    def test_radar_math_matches_reference_vectors(self):
        cases = [
            (
                25000,
                22000,
                [
                    Coordinate(24.524828396473676, 117.99895695280263),
                    Coordinate(24.402952407177416, 118.21956358296477),
                ],
            ),
            (
                35000,
                25000,
                [
                    Coordinate(24.61188675779247, 117.95336665988438),
                    Coordinate(24.406329427956848, 118.32544413061515),
                ],
            ),
            (
                20000,
                20000,
                [
                    Coordinate(24.470519762573105, 118.06285736264282),
                    Coordinate(24.429480237426898, 118.13714263735719),
                ],
            ),
        ]
        for d1, d2, expected in cases:
            actual = solve_candidates(d1, d2)
            assert actual is not None
            for i in range(2):
                self.assertAlmostEqual(actual[i].latitude, expected[i].latitude, delta=1e-11)
                self.assertAlmostEqual(actual[i].longitude, expected[i].longitude, delta=1e-11)

        self.assertIsNone(solve_candidates(1, 1))
        self.assertIsNone(solve_candidates(-10, 20000))
        self.assertIsNone(solve_candidates(float("nan"), 20000))
        self.assertIsNone(solve_candidates(float("inf"), 20000))

    def test_submit_radar_probe_and_candidate_order_and_unique_device_ids(self):
        sent: list[tuple[str, dict]] = []
        replies = iter(
            [
                (400, {"distance": 25000}),
                (400, {"distance": 22000}),
                (400, {}),
                (200, {}),
            ]
        )

        def fake_put(path, payload):
            sent.append((path, payload))
            return next(replies)

        ok, _ = submit_radar(fake_put, "7")
        self.assertTrue(ok)
        self.assertEqual(len(sent), 4)
        expected_coords = [FIRST_POINT, SECOND_POINT] + (solve_candidates(25000, 22000) or [])
        device_ids = set()
        for index, (path, payload) in enumerate(sent):
            self.assertEqual(path, "/api/rollcall/7/answer")
            self.assertEqual(payload["accuracy"], 35)
            self.assertEqual(payload["altitude"], 0)
            self.assertAlmostEqual(payload["latitude"], expected_coords[index].latitude)
            self.assertAlmostEqual(payload["longitude"], expected_coords[index].longitude)
            device_ids.add(payload["deviceId"])
        self.assertEqual(len(device_ids), 4)

    def test_submit_radar_early_exit_failure_and_error_classification(self):
        for seq in (
            [(200, {})],
            [(400, {}), (200, {})],
            [(400, {"distance": 25000}), (400, {"distance": 22000}), (200, None)],
        ):
            calls = []
            it = iter(seq)
            ok, _ = submit_radar(lambda p, d: (calls.append(1) or next(it)), "7")
            self.assertTrue(ok)
            self.assertEqual(len(calls), len(seq))

        fail_seq = iter(
            [(400, {"distance": 25000}), (400, {"distance": 22000}), (400, {}), (400, {})]
        )
        ok, _ = submit_radar(lambda p, d: next(fail_seq), "7")
        self.assertFalse(ok)

        with self.assertRaises(SessionExpiredError):
            submit_radar(lambda p, d: (401, {}), "7")
        with self.assertRaises(UncertainSubmissionError):
            submit_radar(lambda p, d: (502, {}), "7")


class _MockSchoolState:
    def __init__(self) -> None:
        self.routes = {}
        self.requests: list[tuple[str, str, dict, dict | None]] = []

    def handle(self, method: str, path_with_query: str, headers: dict, body: bytes):
        parsed_body = json.loads(body.decode("utf-8")) if body else None
        self.requests.append((method, path_with_query, headers, parsed_body))
        handler = self.routes.get((method, path_with_query))
        if callable(handler):
            return handler(headers, parsed_body)
        if handler is None:
            return 404, {"Content-Type": "application/json"}, json.dumps({"error": "not found"}).encode()
        return handler

    def build_opener(self, cookie_jar: http.cookiejar.CookieJar) -> urllib.request.OpenerDirector:
        state = self

        class _MockHTTPHandler(urllib.request.BaseHandler):
            def _open_mock(self, req: urllib.request.Request):
                split = urllib.parse.urlsplit(req.full_url)
                path_with_query = split.path + (f"?{split.query}" if split.query else "")
                headers = {k.lower(): v for k, v in req.header_items()}
                status, resp_headers, content = state.handle(
                    req.get_method(), path_with_query, headers, req.data or b""
                )
                msg = Message()
                for k, v in resp_headers.items():
                    msg[k] = v
                resp = urllib.response.addinfourl(
                    io.BytesIO(content), msg, req.full_url, code=status
                )
                resp.msg = "Mock"  # type: ignore[attr-defined]
                return resp

            http_open = _open_mock
            https_open = _open_mock

        opener = urllib.request.OpenerDirector()
        opener.add_handler(_MockHTTPHandler())
        opener.add_handler(urllib.request.HTTPCookieProcessor(cookie_jar))
        opener.add_handler(_NoRedirectHandler())
        opener.add_handler(urllib.request.HTTPErrorProcessor())
        opener.add_handler(urllib.request.HTTPDefaultErrorHandler())
        return opener


class TronclassClientTests(unittest.TestCase):
    def _make_client(self, state: _MockSchoolState, base_url: str = "https://lnt.xmu.edu.cn") -> TronclassClient:
        jar = http.cookiejar.CookieJar()
        return TronclassClient(
            base_url=base_url,
            cookie_jar=jar,
            opener=state.build_opener(jar),
            sleep=lambda _s: None,
        )

    def test_redirects_html_and_403_handling_and_cookie_domain_isolation(self):
        state = _MockSchoolState()
        state.routes[("GET", "/api/profile")] = (
            302,
            {"Location": "/login"},
            b"",
        )

        client = self._make_client(state)
        client.set_cookies(
            [
                {"name": "session", "value": "good-cookie", "domain": "lnt.xmu.edu.cn", "path": "/"},
                {"name": "cas_secret", "value": "never-send", "domain": "ids.xmu.edu.cn", "path": "/"},
            ]
        )

        # 302 不跟随重定向，直接视为会话失效
        with self.assertRaises(SessionExpiredError):
            client.get_profile()
        self.assertEqual(len(state.requests), 1)
        cookie_header = state.requests[0][2].get("cookie", "")
        self.assertIn("session=good-cookie", cookie_header)
        self.assertNotIn("cas_secret", cookie_header)

        # 200 HTML 登录页视为会话失效
        state.routes[("GET", "/api/profile")] = (
            200,
            {"Content-Type": "text/html"},
            b"<!DOCTYPE html><html>Login</html>",
        )
        with self.assertRaises(SessionExpiredError):
            client.get_profile()

        # 403 查询视为权限 ApiError
        state.routes[("GET", "/api/profile")] = (
            403,
            {"Content-Type": "application/json"},
            b"{}",
        )
        with self.assertRaises(ApiError):
            client.get_profile()

    def test_courses_daily_rollcalls_and_radar_fallback_to_student_rollcalls(self):
        state = _MockSchoolState()
        state.routes[("GET", "/api/current-semester-info")] = (
            200,
            {"Content-Type": "application/json"},
            json.dumps({"semester": {"id": 35}, "academic_year": {"id": 14}}).encode(),
        )
        state.routes[("POST", "/api/my-courses")] = lambda _h, body: (
            200,
            {"Content-Type": "application/json"},
            json.dumps(
                {
                    "courses": (
                        [{"id": 101, "display_name": "软件工程"}]
                        if body["page"] == 1
                        else [{"id": 101, "display_name": "软件工程"}, {"id": 102, "name": "编译原理"}]
                    ),
                    "pages": 2,
                }
            ).encode(),
        )
        # 跨 UTC 零点双日合并
        state.routes[("GET", "/api/timetable_rollcalls?course_ids=101&rollcall_date=2026-10-14")] = (
            200,
            {"Content-Type": "application/json"},
            json.dumps(
                {
                    "rollcalls": [
                        {
                            "id": 700,
                            "course": {"id": 101},
                            "rollcall_time": "2026-10-14T23:55:00Z",
                            "status": "finished",
                        }
                    ]
                }
            ).encode(),
        )
        state.routes[("GET", "/api/timetable_rollcalls?course_ids=101&rollcall_date=2026-10-15")] = (
            200,
            {"Content-Type": "application/json"},
            json.dumps({"rollcalls": []}).encode(),
        )
        # 雷达签到 timetable 返回空，触发回退 /api/rollcall/{id}/student_rollcalls（且根字段无 id）
        state.routes[("GET", "/api/rollcall/888/student_rollcalls")] = (
            200,
            {"Content-Type": "application/json"},
            json.dumps(
                {
                    "status": "in_progress",
                    "is_radar": True,
                    "is_number": False,
                    "student_rollcalls": [
                        {"student_id": 1, "status": "on_call"},
                        {"student_id": 2, "status": "absent"},
                    ],
                }
            ).encode(),
        )

        client = self._make_client(state)
        courses = client.get_courses()
        self.assertEqual([c.id for c in courses], ["101", "102"])

        daily = client.get_daily_rollcalls("101", "2026-10-15")
        self.assertEqual([r["id"] for r in daily], [700])

        radar_item = RollcallItem(
            id="888",
            course_id="101",
            kind=AttendanceKind.RADAR,
            activity_status="in_progress",
            started_at="2026-10-15T02:00:00Z",
        )
        detail = client.fetch_rollcall_detail(radar_item, "2", datetime(2026, 10, 15, 10, 5, tzinfo=SCHOOL_TIMEZONE))
        assert detail.summary is not None
        self.assertEqual(detail.summary.signed, 1)
        self.assertEqual(detail.summary.total, 2)
        self.assertEqual(detail.personal_status, "absent")

    def test_submit_number_rollcall_confirmed_and_uncertain_never_retries_put(self):
        state = _MockSchoolState()
        put_calls = 0
        readback_status = "on_call"

        def handle_put(_h, body):
            nonlocal put_calls
            put_calls += 1
            self.assertEqual(body["numberCode"], "0012")
            return 200, {"Content-Type": "application/json"}, b"{}"

        def handle_timetable(_h, _b):
            return (
                200,
                {"Content-Type": "application/json"},
                json.dumps(
                    {
                        "rollcalls": [
                            {
                                "id": 55,
                                "course": {"id": 101},
                                "status": "in_progress",
                                "is_number": True,
                                "number_code": "0012",
                                "student_rollcalls": [
                                    {"student_id": 9, "status": readback_status}
                                ],
                            }
                        ]
                    }
                ).encode(),
            )

        state.routes[("PUT", "/api/rollcall/55/answer_number_rollcall")] = handle_put
        state.routes[("GET", "/api/timetable_rollcalls?course_ids=101&rollcall_date=2026-10-15")] = handle_timetable

        client = self._make_client(state)
        item = RollcallItem(
            id="55",
            course_id="101",
            kind=AttendanceKind.NUMBER,
            activity_status="in_progress",
            number_code="0012",
            started_at="2026-10-15T02:10:00Z",
        )
        res_ok = client.submit_number_rollcall(item, "9")
        self.assertEqual(res_ok.outcome, SubmissionOutcome.CONFIRMED_SUCCESS)
        self.assertEqual(put_calls, 1)

        # 回查未确认时返回 UNCERTAIN，只发过 1 次 PUT
        put_calls = 0
        readback_status = "absent"
        res_uncertain = client.submit_number_rollcall(item, "9")
        self.assertEqual(res_uncertain.outcome, SubmissionOutcome.UNCERTAIN)
        self.assertEqual(put_calls, 1)

        # PUT 返回 500 抛出 UncertainSubmissionError
        state.routes[("PUT", "/api/rollcall/55/answer_number_rollcall")] = (500, {}, b"err")
        with self.assertRaises(UncertainSubmissionError):
            client.submit_number_rollcall(item, "9")

        # 雷达签到确认专用 Referer / Accept 请求头及两步求交提交
        radar_replies = iter(
            [
                (400, {"Content-Type": "application/json"}, json.dumps({"distance": 25000}).encode()),
                (400, {"Content-Type": "application/json"}, json.dumps({"distance": 22000}).encode()),
                (400, {"Content-Type": "application/json"}, b"{}"),
                (200, {"Content-Type": "application/json"}, b""),
            ]
        )
        radar_headers_seen: list[dict] = []

        def handle_radar_put(headers, _body):
            radar_headers_seen.append(headers)
            return next(radar_replies)

        state.routes[("PUT", "/api/rollcall/77/answer")] = handle_radar_put
        radar_res = client.submit_radar_rollcall(
            RollcallItem(id="77", course_id="101", kind=AttendanceKind.RADAR)
        )
        self.assertEqual(radar_res.outcome, SubmissionOutcome.CONFIRMED_SUCCESS)
        self.assertEqual(len(radar_headers_seen), 4)
        self.assertEqual(
            radar_headers_seen[0].get("referer"),
            "https://ids.xmu.edu.cn/authserver/login",
        )
        self.assertIn("text/html", radar_headers_seen[0].get("accept", ""))


class _PipeEnd:
    """进程内双工字节流桩，替代本地 TCP socket 以便在无网络沙箱运行 WebSocket 帧测试。"""

    def __init__(self, rx_buf: bytearray, rx_cond: threading.Condition, tx_buf: bytearray, tx_cond: threading.Condition, closed_flag: list[bool]) -> None:
        self._rx_buf = rx_buf
        self._rx_cond = rx_cond
        self._tx_buf = tx_buf
        self._tx_cond = tx_cond
        self._closed = closed_flag

    def settimeout(self, _timeout: float) -> None:
        return

    def sendall(self, data: bytes) -> None:
        with self._tx_cond:
            if self._closed[0]:
                raise OSError("socket closed")
            self._tx_buf.extend(data)
            self._tx_cond.notify_all()

    def recv(self, size: int) -> bytes:
        with self._rx_cond:
            while not self._rx_buf and not self._closed[0]:
                self._rx_cond.wait(timeout=1.0)
            if not self._rx_buf:
                return b""
            chunk = bytes(self._rx_buf[:size])
            del self._rx_buf[:size]
            return chunk

    def close(self) -> None:
        self._closed[0] = True
        with self._rx_cond:
            self._rx_cond.notify_all()
        with self._tx_cond:
            self._tx_cond.notify_all()


def _make_duplex_sockets() -> tuple[_PipeEnd, _PipeEnd]:
    buf_a = bytearray()
    buf_b = bytearray()
    cond_a = threading.Condition()
    cond_b = threading.Condition()
    closed = [False]
    client_end = _PipeEnd(buf_a, cond_a, buf_b, cond_b, closed)
    server_end = _PipeEnd(buf_b, cond_b, buf_a, cond_a, closed)
    return client_end, server_end


class _FakeDriver:
    def __init__(self, steps: list[dict], domain: str = "lnt.xmu.edu.cn") -> None:
        self._steps = list(steps)
        self._domain = domain
        self.current_index = 0
        self.navigated: list[str] = []
        self.evaluated: list[str] = []

    def _current(self) -> dict:
        idx = min(self.current_index, len(self._steps) - 1)
        return self._steps[idx]

    def navigate(self, url: str) -> None:
        self.navigated.append(url)

    def location(self) -> str:
        step = self._current()
        if step.get("advance_on_location"):
            self.current_index += 1
        return step["url"]

    def evaluate(self, script: str):
        self.evaluated.append(script)
        step = self._current()
        if "type=userNameLogin" in script and "#pwdFromId #username" not in script:
            self.current_index += 1
            return None
        if "#login_submit" in script:
            self.current_index += 1
            return step.get("submit_outcome", "submitted")
        if "window.location.href" in script:
            return step["url"]
        return step.get("observe", "waiting")

    def cookies(self, url: str) -> list[dict]:
        return [{"name": "session", "value": "ok", "domain": self._domain, "path": "/"}]


class AuthAndWebSocketTests(unittest.TestCase):
    def _make_profile_client(self, user_no: str) -> TronclassClient:
        state = _MockSchoolState()
        state.routes[("GET", "/api/profile")] = (
            200,
            {"Content-Type": "application/json"},
            json.dumps(
                {
                    "id": 710001,
                    "user_no": user_no,
                    "name": "测试同学",
                    "email": "alias@xmu.edu.cn",
                }
            ).encode(),
        )
        jar = http.cookiejar.CookieJar()
        return TronclassClient(
            base_url="https://lnt.xmu.edu.cn",
            cookie_jar=jar,
            opener=state.build_opener(jar),
        )

    def test_auth_state_machine_switch_submit_and_profile_verification(self):
        base_url = "https://lnt.xmu.edu.cn"
        account = Account(username="20260001", password="secret-password")
        driver = _FakeDriver(
            [
                {"url": "https://ids.xmu.edu.cn/authserver/login", "observe": "switch"},
                {"url": "https://ids.xmu.edu.cn/authserver/login", "observe": "ready", "submit_outcome": "submitted"},
                {"url": f"{base_url}/user/index"},
            ]
        )
        session = authenticate_with_driver(
            driver,
            account,
            self._make_profile_client("20260001"),
            school_url=base_url,
            auth_origin="https://ids.xmu.edu.cn",
            sleep=lambda _s: None,
        )
        self.assertEqual(session.profile.id, "710001")
        self.assertEqual(session.profile.account, "20260001")

        # 账号不匹配拦截
        mismatch_driver = _FakeDriver([{"url": f"{base_url}/user/index"}])
        with self.assertRaises(AuthError):
            authenticate_with_driver(
                mismatch_driver,
                Account(username="other-user", password="secret-password"),
                self._make_profile_client("20260001"),
                school_url=base_url,
                auth_origin="https://ids.xmu.edu.cn",
                sleep=lambda _s: None,
            )

    def test_auth_captcha_and_credentials_origin_guard(self):
        base_url = "https://lnt.xmu.edu.cn"
        account = Account(username="20260001", password="secret-password")
        # 验证码未开 --show-browser 直接拒绝
        captcha_driver = _FakeDriver(
            [{"url": "https://ids.xmu.edu.cn/authserver/login", "observe": "manual"}]
        )
        with self.assertRaises(AuthError) as ctx:
            authenticate_with_driver(
                captcha_driver,
                account,
                self._make_profile_client("20260001"),
                show_browser=False,
                sleep=lambda _s: None,
            )
        self.assertIn("--show-browser", str(ctx.exception))

        # 开启 --show-browser 后代填账密但不自动提交，等待人工通过后登录成功
        manual_driver = _FakeDriver(
            [
                {
                    "url": "https://ids.xmu.edu.cn/authserver/login",
                    "observe": "manual",
                    "submit_outcome": "filled",
                },
                {"url": f"{base_url}/user/index"},
            ]
        )
        session = authenticate_with_driver(
            manual_driver,
            account,
            self._make_profile_client("20260001"),
            show_browser=True,
            school_url=base_url,
            auth_origin="https://ids.xmu.edu.cn",
            sleep=lambda _s: None,
        )
        self.assertEqual(session.profile.id, "710001")

        # 非学校认证源绝不注入凭证脚本
        rogue_driver = _FakeDriver(
            [{"url": "https://evil.example/login", "observe": "ready"}]
        )
        clock = [0.0]

        def fake_now():
            clock[0] += 10.0
            return clock[0]

        with self.assertRaises(AuthError):
            authenticate_with_driver(
                rogue_driver,
                account,
                self._make_profile_client("20260001"),
                school_url=base_url,
                auth_origin="https://ids.xmu.edu.cn",
                now=fake_now,
                sleep=lambda _s: None,
            )
        self.assertEqual(rogue_driver.evaluated, [])

    def test_loopback_websocket_rejects_non_loopback_and_handles_frames(self):
        with self.assertRaises(AuthError):
            LoopbackWebSocket("ws://example.com:9222/devtools/page/1")

        client_sock, conn = _make_duplex_sockets()
        received_from_client: list[str] = []
        server_errors: list[Exception] = []

        def recv_exact(sock: _PipeEnd, n: int) -> bytes:
            buf = bytearray()
            while len(buf) < n:
                chunk = sock.recv(n - len(buf))
                if not chunk:
                    raise EOFError("unexpected eof")
                buf.extend(chunk)
            return bytes(buf)

        def ws_server():
            try:
                req = b""
                while b"\r\n\r\n" not in req:
                    req += conn.recv(4096)
                key = ""
                for line in req.decode("latin-1").split("\r\n"):
                    if line.lower().startswith("sec-websocket-key:"):
                        key = line.split(":", 1)[1].strip()
                accept = base64.b64encode(
                    hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()
                ).decode("ascii")
                conn.sendall(
                    (
                        "HTTP/1.1 101 Switching Protocols\r\n"
                        "Upgrade: websocket\r\n"
                        "Connection: Upgrade\r\n"
                        f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                    ).encode("ascii")
                )

                # 读取客户端发送的文本帧（需带掩码）
                hdr = recv_exact(conn, 2)
                b2 = hdr[1]
                assert b2 & 0x80
                length = b2 & 0x7F
                mask = recv_exact(conn, 4)
                payload = recv_exact(conn, length)
                text = bytes(b ^ mask[i % 4] for i, b in enumerate(payload)).decode("utf-8")
                received_from_client.append(text)

                # 发送 Ping 帧 + 分片文本帧（FIN=0 接着 FIN=1，且包含 16-bit 长度）
                conn.sendall(bytes([0x89, 0x04]) + b"ping")
                pong_hdr = recv_exact(conn, 2)
                assert (pong_hdr[0] & 0x0F) == 0xA
                pong_mask = recv_exact(conn, 4)
                pong_payload = bytes(b ^ pong_mask[i % 4] for i, b in enumerate(recv_exact(conn, 4)))
                assert pong_payload == b"ping"

                part1 = b'{"id": 1, '
                part2 = b'"result": "' + (b"a" * 300) + b'"}'
                conn.sendall(bytes([0x01, len(part1)]) + part1)
                conn.sendall(bytes([0x80, 126]) + struct.pack("!H", len(part2)) + part2)
            except Exception as err:  # pragma: no cover
                server_errors.append(err)

        t = threading.Thread(target=ws_server, daemon=True)
        t.start()

        with patch("rollbot.auth.socket.create_connection", return_value=client_sock):
            ws = LoopbackWebSocket("ws://127.0.0.1:9222/devtools/page/1", timeout=5.0)
            ws.send_text('{"id":1,"method":"Runtime.evaluate"}')
            reply = ws.recv_text()
            ws.close()
        t.join(timeout=3.0)

        self.assertEqual(server_errors, [])
        self.assertEqual(received_from_client, ['{"id":1,"method":"Runtime.evaluate"}'])
        self.assertEqual(json.loads(reply), {"id": 1, "result": "a" * 300})


class _StubBotClient:
    def __init__(self) -> None:
        self.polls: list[list[RollcallItem]] = []
        self.details: dict[str, list[RollcallItem]] = {}
        self.courses: list[Course] = []
        self.number_submissions: list[RollcallItem] = []
        self.radar_submissions: list[RollcallItem] = []
        self.active_errors: list[Exception | None] = []
        self.submit_side_effect: Exception | None = None
        self.next_result: SubmissionResult | None = None

    def get_courses(self) -> list[Course]:
        return list(self.courses)

    def get_active_rollcalls(self, student_id: str) -> list[RollcallItem]:
        if self.active_errors:
            err = self.active_errors.pop(0)
            if err is not None:
                raise err
        if self.polls:
            return self.polls.pop(0)
        return []

    def fetch_rollcall_detail(
        self, item: RollcallItem, student_id: str, now: datetime
    ) -> RollcallItem:
        seq = self.details.get(item.id)
        if seq:
            return seq.pop(0) if len(seq) > 1 else seq[0]
        return item

    def submit_number_rollcall(
        self, item: RollcallItem, student_id: str, now: datetime
    ) -> SubmissionResult:
        if self.submit_side_effect is not None:
            raise self.submit_side_effect
        self.number_submissions.append(item)
        if self.next_result is not None:
            return self.next_result
        return SubmissionResult(
            outcome=SubmissionOutcome.CONFIRMED_SUCCESS,
            message=f"数字签到成功（签到码 {item.number_code}）",
            code=item.number_code,
        )

    def submit_radar_rollcall(self, item: RollcallItem) -> SubmissionResult:
        if self.submit_side_effect is not None:
            raise self.submit_side_effect
        self.radar_submissions.append(item)
        if self.next_result is not None:
            return self.next_result
        return SubmissionResult(
            outcome=SubmissionOutcome.CONFIRMED_SUCCESS,
            message="雷达签到成功",
        )


def _item_with_ratio(
    rollcall_id: str,
    signed: int,
    total: int,
    *,
    kind: AttendanceKind = AttendanceKind.NUMBER,
    code: str | None = "1234",
    course_id: str | None = "110405",
    course_name: str = "软件工程",
    personal_status: str | None = "absent",
) -> RollcallItem:
    return RollcallItem(
        id=rollcall_id,
        course_id=course_id,
        course_name=course_name,
        kind=kind,
        activity_status="in_progress",
        personal_status=personal_status,
        is_expired=False,
        number_code=code,
        started_at="2026-10-15T02:10:00Z",
        summary=AttendanceSummary(
            total=total,
            signed=signed,
            unsigned=total - signed,
            unknown=0,
            status_counts={"on_call": signed, "absent": total - signed},
        ),
    )


class RollBotEngineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.profile = Profile(id="42", account="20260001", name="测试学生")
        self.now = datetime(2026, 10, 15, 10, 15, 0, tzinfo=SCHOOL_TIMEZONE)

    def test_waits_until_threshold_reached_then_submits_once_with_interval_a(self):
        client = _StubBotClient()
        active = RollcallItem(
            id="455688",
            course_id="110405",
            course_name="软件工程",
            kind=AttendanceKind.NUMBER,
            activity_status="in_progress",
            personal_status="absent",
            is_expired=False,
        )
        # 四轮均出现同一条进行中签到，人数从 20% -> 45% -> 60%（达标提交），第 4 轮已终态不重复提交
        client.polls = [[active], [active], [active], [active]]
        client.details["455688"] = [
            _item_with_ratio("455688", 20, 100, code="0012"),
            _item_with_ratio("455688", 45, 100, code="0012"),
            _item_with_ratio("455688", 60, 100, code="0012"),
        ]
        waits: list[float] = []
        logs: list[str] = []
        engine = RollBotEngine(
            client=client,  # type: ignore[arg-type]
            profile=self.profile,
            config=BotConfig(interval_seconds=7.5, threshold_percent=50.0, max_polls=4),
            log=logs.append,
            now=lambda: self.now,
            wait=waits.append,
        )
        stats = engine.run()

        self.assertEqual(stats.poll_count, 4)
        self.assertEqual(stats.submitted_count, 1)
        self.assertEqual(len(client.number_submissions), 1)
        self.assertEqual(client.number_submissions[0].number_code, "0012")
        self.assertEqual(waits, [7.5, 7.5, 7.5])
        self.assertTrue(any("20/100" in line and "继续等待" in line for line in logs))
        self.assertTrue(any("45/100" in line and "继续等待" in line for line in logs))
        self.assertTrue(any("60/100" in line for line in logs))
        self.assertTrue(any("数字签到成功" in line for line in logs))

    def test_dry_run_and_radar_and_course_filter_and_unsupported_skip(self):
        client = _StubBotClient()
        # 第一条：目标课程缺少 course_id，按课程名反查匹配后触发干跑演练
        # 第二条：非目标课程，过滤忽略
        r_target = RollcallItem(
            id="10",
            course_id=None,
            course_name="编译原理",
            kind=AttendanceKind.NUMBER,
            activity_status="in_progress",
            personal_status="absent",
        )
        r_other = RollcallItem(
            id="11",
            course_id="999",
            course_name="体育",
            kind=AttendanceKind.NUMBER,
            activity_status="in_progress",
            personal_status="absent",
        )
        client.courses = [Course(id="202", name="编译原理"), Course(id="999", name="体育")]
        client.polls = [[r_target, r_other]]
        client.details["10"] = [
            _item_with_ratio("10", 8, 10, course_id="202", course_name="编译原理", code="8899")
        ]
        logs: list[str] = []
        engine_dry = RollBotEngine(
            client=client,  # type: ignore[arg-type]
            profile=self.profile,
            config=BotConfig(
                interval_seconds=5,
                threshold_percent=50,
                course_id="202",
                dry_run=True,
                max_polls=1,
            ),
            log=logs.append,
            now=lambda: self.now,
            wait=lambda _s: None,
        )
        stats_dry = engine_dry.run()
        self.assertEqual(stats_dry.dry_run_count, 1)
        self.assertEqual(len(client.number_submissions), 0)
        self.assertTrue(any("演练模式" in line for line in logs))

        # 雷达签到 + 不支持类型 + 已签到跳过
        client2 = _StubBotClient()
        radar_active = RollcallItem(
            id="20",
            course_id="101",
            kind=AttendanceKind.RADAR,
            activity_status="in_progress",
            personal_status="absent",
        )
        qr_active = RollcallItem(
            id="21",
            course_id="101",
            kind=AttendanceKind.OTHER,
            activity_status="in_progress",
            personal_status="absent",
        )
        signed_active = RollcallItem(
            id="22",
            course_id="101",
            kind=AttendanceKind.NUMBER,
            activity_status="in_progress",
            personal_status="on_call_fine",
        )
        client2.polls = [[radar_active, qr_active, signed_active]]
        client2.details["20"] = [
            _item_with_ratio("20", 30, 40, kind=AttendanceKind.RADAR, code=None)
        ]
        engine2 = RollBotEngine(
            client=client2,  # type: ignore[arg-type]
            profile=self.profile,
            config=BotConfig(interval_seconds=5, threshold_percent=70, max_polls=1),
            now=lambda: self.now,
            wait=lambda _s: None,
        )
        stats2 = engine2.run()
        self.assertEqual(stats2.submitted_count, 1)
        self.assertEqual(stats2.skipped_unsupported_count, 1)
        self.assertEqual(stats2.already_signed_count, 1)
        self.assertEqual(len(client2.radar_submissions), 1)

    def test_relogin_on_session_expiry_and_uncertain_readonly_upgrade(self):
        client = _StubBotClient()
        renewed_client = _StubBotClient()
        relogins = 0

        def do_relogin():
            nonlocal relogins
            relogins += 1
            return AuthSession(profile=self.profile, client=renewed_client)  # type: ignore[arg-type]

        item_active = RollcallItem(
            id="30",
            course_id="101",
            kind=AttendanceKind.NUMBER,
            activity_status="in_progress",
            personal_status="absent",
        )
        # 第 1 轮先会话失效，触发自动重登后切到 renewed_client，且提交结果为 UNCERTAIN
        client.active_errors = [SessionExpiredError("expired")]
        renewed_client.polls = [
            [item_active],  # 第 1 轮重登后查到
            [item_active],  # 第 2 轮仍显示 absent，只读回查确认已签到
        ]
        renewed_client.details["30"] = [
            _item_with_ratio("30", 9, 10, code="4321", personal_status="absent"),
            _item_with_ratio("30", 10, 10, code="4321", personal_status="on_call"),
        ]
        renewed_client.next_result = SubmissionResult(
            outcome=SubmissionOutcome.UNCERTAIN,
            message="暂未确认状态",
            code="4321",
        )

        engine = RollBotEngine(
            client=client,  # type: ignore[arg-type]
            profile=self.profile,
            config=BotConfig(interval_seconds=2, threshold_percent=50, max_polls=2),
            relogin=do_relogin,
            now=lambda: self.now,
            wait=lambda _s: None,
        )
        stats = engine.run()

        self.assertEqual(relogins, 1)
        self.assertEqual(stats.relogin_count, 1)
        # 绝不重发 PUT，第二次只读确认后升级为 submitted
        self.assertEqual(len(renewed_client.number_submissions), 1)
        self.assertEqual(stats.submitted_count, 1)
        self.assertEqual(stats.uncertain_count, 0)
        self.assertEqual(engine._states["30"], TrackState.DONE_SUBMITTED)

        # 网络 ApiError 记警告不崩溃，连续重登超限才停止
        net_client = _StubBotClient()
        net_client.active_errors = [ApiError("timeout")]
        engine_net = RollBotEngine(
            client=net_client,  # type: ignore[arg-type]
            profile=self.profile,
            config=BotConfig(interval_seconds=1, threshold_percent=50, max_polls=1),
            now=lambda: self.now,
            wait=lambda _s: None,
        )
        self.assertEqual(engine_net.run().poll_count, 1)

        expired_client = _StubBotClient()
        expired_client.active_errors = [SessionExpiredError("expired")]
        engine_limit = RollBotEngine(
            client=expired_client,  # type: ignore[arg-type]
            profile=self.profile,
            config=BotConfig(interval_seconds=1, threshold_percent=50, max_relogins=1),
            relogin=lambda: AuthSession(profile=self.profile, client=expired_client),  # type: ignore[arg-type]
            now=lambda: self.now,
            wait=lambda _s: None,
        )
        expired_client.active_errors.append(SessionExpiredError("still expired"))
        with self.assertRaises(RollbotError):
            engine_limit.run()


class CliEntrypointTests(unittest.TestCase):
    def test_help_and_invalid_args_never_touch_account_or_login(self):
        def forbid_login(*_args, **_kwargs):
            raise AssertionError("参数错误或帮助不应触发登录")

        def forbid_account(*_args, **_kwargs):
            raise AssertionError("参数错误或帮助不应读取账号")

        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            code = cli_main(
                ["--help"],
                login_fn=forbid_login,
                load_account_fn=forbid_account,
                out_stream=out,
            )
        self.assertEqual(code, 0)
        self.assertIn("--interval", out.getvalue())
        self.assertIn("--threshold", out.getvalue())

        bad_cases = [
            ["-i", "0", "-t", "50"],
            ["-i", "-2", "-t", "50"],
            ["-i", "nan", "-t", "50"],
            ["-i", "inf", "-t", "50"],
            ["-i", "5", "-t", "-1"],
            ["-i", "5", "-t", "101"],
            ["-i", "5", "-t", "nan"],
            ["--course-id", "0", "-i", "5", "-t", "50"],
            ["-i", "5"],  # 非 TTY 缺 B
        ]
        for argv in bad_cases:
            with self.subTest(argv=argv):
                buf = io.StringIO()
                with redirect_stdout(buf), redirect_stderr(buf):
                    code = cli_main(
                        argv,
                        login_fn=forbid_login,
                        load_account_fn=forbid_account,
                        stdin_isatty=lambda: False,
                        out_stream=buf,
                    )
                self.assertEqual(code, 2)

    def test_percent_threshold_interactive_prompts_and_max_polls(self):
        stub_client = _StubBotClient()
        stub_client.polls = [[], []]
        profile = Profile(id="42", account="20260001", name="学习者")
        captured_config: list[BotConfig] = []

        def fake_login(account, **_kwargs):
            self.assertEqual(account.username, "20260001")
            return AuthSession(profile=profile, client=stub_client)  # type: ignore[arg-type]

        answers = iter(["bad", "0", "3.5", "120%", "66.5%"])
        out = io.StringIO()
        with patch("rollbot.cli.RollBotEngine", wraps=RollBotEngine) as spy_engine:
            code = cli_main(
                ["--dry-run", "--max-polls", "2"],
                login_fn=fake_login,
                load_account_fn=lambda _p: Account("20260001", "pwd"),
                resolve_account_path_fn=lambda _d: Path("/offline/account.json"),
                input_fn=lambda _prompt: next(answers),
                stdin_isatty=lambda: True,
                out_stream=out,
                wait_fn=lambda sec: captured_config.append(sec),
            )
            self.assertEqual(code, 0)
            cfg = spy_engine.call_args.kwargs["config"]
            self.assertEqual(cfg.interval_seconds, 3.5)
            self.assertEqual(cfg.threshold_percent, 66.5)
            self.assertTrue(cfg.dry_run)
        self.assertEqual(captured_config, [3.5])
        self.assertIn("轮询 2 次", out.getvalue())

    def test_keyboard_interrupt_exits_with_130(self):
        stub_client = _StubBotClient()
        profile = Profile(id="42", account="20260001", name="学习者")

        def raise_interrupt(_sec):
            raise KeyboardInterrupt

        out = io.StringIO()
        code = cli_main(
            ["-i", "5", "-t", "50%"],
            login_fn=lambda _acc, **_kw: AuthSession(profile=profile, client=stub_client),  # type: ignore[arg-type]
            load_account_fn=lambda _p: Account("20260001", "pwd"),
            resolve_account_path_fn=lambda _d: Path("/offline/account.json"),
            stdin_isatty=lambda: False,
            out_stream=out,
            wait_fn=raise_interrupt,
        )
        self.assertEqual(code, 130)
        self.assertIn("0.1.0", __version__)


if __name__ == "__main__":
    unittest.main()
