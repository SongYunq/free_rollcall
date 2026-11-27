"""雷达签到双点测距与候选坐标求解实现。

Adapted from KrsMt-0113/XMU-Rollcall-Bot c7de02b (verify.py) and
ios/FreeRollcall/Core/RadarSubmission.swift.
Copyright (c) 2025 KrsMt. MIT License.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
import re
from typing import Any, Callable
import uuid

from .models import ApiError, SessionExpiredError, UncertainSubmissionError


@dataclass(frozen=True)
class Coordinate:
    """经纬度坐标点。"""

    latitude: float
    longitude: float


FIRST_POINT = Coordinate(24.3, 118.0)
SECOND_POINT = Coordinate(24.6, 118.2)
EARTH_RADIUS_M = 6_371_000.0


def _latlon_to_xy(
    point: Coordinate,
    lat0: float,
    lon0: float,
) -> tuple[float, float]:
    x = (
        math.radians(point.longitude - lon0)
        * EARTH_RADIUS_M
        * math.cos(math.radians(lat0))
    )
    y = math.radians(point.latitude - lat0) * EARTH_RADIUS_M
    return x, y


def _xy_to_latlon(
    x: float,
    y: float,
    lat0: float,
    lon0: float,
) -> Coordinate:
    lat = lat0 + math.degrees(y / EARTH_RADIUS_M)
    lon = lon0 + math.degrees(x / (EARTH_RADIUS_M * math.cos(math.radians(lat0))))
    return Coordinate(lat, lon)


def _is_valid_distance(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value >= 0
    )


def solve_candidates(distance1: float, distance2: float) -> list[Coordinate] | None:
    """以两个探测点为圆心、服务端返回距离为半径求两圆交点，返回最多两个候选坐标。"""
    if not _is_valid_distance(distance1) or not _is_valid_distance(distance2):
        return None

    d1 = float(distance1)
    d2 = float(distance2)
    lat0 = (FIRST_POINT.latitude + SECOND_POINT.latitude) / 2.0
    lon0 = (FIRST_POINT.longitude + SECOND_POINT.longitude) / 2.0

    x1, y1 = _latlon_to_xy(FIRST_POINT, lat0, lon0)
    x2, y2 = _latlon_to_xy(SECOND_POINT, lat0, lon0)
    d = math.hypot(x2 - x1, y2 - y1)

    if d <= 0 or d > d1 + d2 or d < abs(d1 - d2):
        return None

    a = (d1 * d1 - d2 * d2 + d * d) / (2.0 * d)
    h_squared = d1 * d1 - a * a
    if h_squared < 0:
        return None

    h = math.sqrt(h_squared)
    xm = x1 + a * (x2 - x1) / d
    ym = y1 + a * (y2 - y1) / d
    rx = -(y2 - y1) * (h / d)
    ry = (x2 - x1) * (h / d)

    return [
        _xy_to_latlon(xm + rx, ym + ry, lat0, lon0),
        _xy_to_latlon(xm - rx, ym - ry, lat0, lon0),
    ]


def build_radar_payload(
    point: Coordinate,
    device_id: str | None = None,
) -> dict[str, Any]:
    """构造与参考版本一致的雷达签到提交载荷，每次默认生成全新 deviceId。"""
    return {
        "accuracy": 35,
        "altitude": 0,
        "altitudeAccuracy": None,
        "deviceId": device_id or str(uuid.uuid4()),
        "heading": None,
        "latitude": point.latitude,
        "longitude": point.longitude,
        "speed": None,
    }


def submit_radar(
    send_put: Callable[[str, dict[str, Any]], tuple[int, Any]],
    rollcall_id: str,
) -> tuple[bool, str]:
    """按参考顺序发送双点探测与候选坐标提交，任一命中 HTTP 200 即返回成功。"""
    if not isinstance(rollcall_id, str) or not re.fullmatch(r"[0-9]+", rollcall_id):
        raise ApiError("签到编号格式有误，无法执行雷达签到")

    path = f"/api/rollcall/{rollcall_id}/answer"

    def try_point(point: Coordinate) -> tuple[int, Any]:
        status, body = send_put(path, build_radar_payload(point))
        if status in (401, 403) or 300 <= status < 400:
            raise SessionExpiredError("登录已失效，请重新登录后重试")
        if status == 408 or status >= 500:
            raise UncertainSubmissionError("雷达签到请求超时或服务响应异常，请核对签到状态")
        return status, body

    s1, j1 = try_point(FIRST_POINT)
    if s1 == 200:
        return True, "雷达签到成功（探测点 1 直接命中）"

    s2, j2 = try_point(SECOND_POINT)
    if s2 == 200:
        return True, "雷达签到成功（探测点 2 直接命中）"

    d1 = j1.get("distance") if isinstance(j1, dict) else None
    d2 = j2.get("distance") if isinstance(j2, dict) else None
    if not _is_valid_distance(d1) or not _is_valid_distance(d2):
        return False, "雷达响应缺少有效距离信息，本次签到未完成"

    candidates = solve_candidates(float(d1), float(d2))
    if not candidates:
        return False, "雷达距离无法求得有效交点，本次签到未完成"

    s3, _ = try_point(candidates[0])
    if s3 == 200:
        return True, "雷达签到成功（候选坐标 1 命中）"

    s4, _ = try_point(candidates[1])
    if s4 == 200:
        return True, "雷达签到成功（候选坐标 2 命中）"

    return False, f"雷达签到未通过（候选坐标均未返回 200，最后状态码 {s4}）"
