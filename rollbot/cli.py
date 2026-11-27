"""rollbot 命令行入口：参数解析、交互参数引导、信号退出与日志展示。"""

from __future__ import annotations

import argparse
from decimal import Decimal, InvalidOperation
import math
import os
import re
import signal
import sys
import threading
import time
from typing import Any, Callable, Sequence

from .auth import login as default_login
from .engine import BotConfig, BotStats, RollBotEngine
from .models import RollbotError
from .store import AccountConfigError, load_account, resolve_account_path


_COLORS = {
    "[SUCCESS]": "\033[32m",
    "[ERROR]": "\033[31m",
    "[WARN]": "\033[33m",
}


class _CliParser(argparse.ArgumentParser):
    """自定义错误行为以便统一返回退出码 2。"""

    def error(self, message: str) -> None:
        raise ValueError(message)


def make_terminal_logger(stream: Any = None) -> Callable[[str], None]:
    """构建带级别着色的终端日志回调；非 TTY 或 NO_COLOR 时自动关闭转义码。"""
    target = sys.stdout if stream is None else stream

    def _log(message: str) -> None:
        use_color = (
            hasattr(target, "isatty")
            and target.isatty()
            and not os.environ.get("NO_COLOR")
            and os.environ.get("TERM") != "dumb"
        )
        if use_color:
            stripped = message.lstrip()
            for prefix, color in _COLORS.items():
                if stripped.startswith(prefix):
                    print(f"{color}{message}\033[0m", file=target, flush=True)
                    return
        print(message, file=target, flush=True)

    return _log


def parse_interval(value: str) -> float:
    """解析轮询间隔参数 A（必须为大于 0 的有限浮点数）。"""
    text = value.strip()
    try:
        number = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError("参数 A（轮询间隔）必须为大于 0 的数字") from None
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("参数 A（轮询间隔）必须大于 0")
    return number


def parse_threshold(value: str) -> float:
    """解析人数比例阈值参数 B（0~100，支持 '50' 或 '50%' 写法）。"""
    text = value.strip()
    if text.endswith("%") or text.endswith("％"):
        text = text[:-1].strip()
    if not text:
        raise argparse.ArgumentTypeError("参数 B（人数百分比阈值）不能为空")
    try:
        dec = Decimal(text)
    except InvalidOperation:
        raise argparse.ArgumentTypeError("参数 B（人数百分比阈值）必须为 0 到 100 的数字") from None
    if not dec.is_finite() or dec < 0 or dec > 100:
        raise argparse.ArgumentTypeError("参数 B（人数百分比阈值）必须在 0 到 100 之间")
    return float(dec)


def parse_positive_id(value: str) -> str:
    """解析正整数编号（如课程 ID）。"""
    text = value.strip()
    if not re.fullmatch(r"[0-9]+", text):
        raise argparse.ArgumentTypeError("请输入大于 0 的整数编号")
    normalized = text.lstrip("0")
    if not normalized:
        raise argparse.ArgumentTypeError("请输入大于 0 的整数编号")
    return normalized


def parse_positive_int(value: str) -> int:
    """解析正整数计数。"""
    normalized = parse_positive_id(value)
    return int(normalized)


def create_parser() -> argparse.ArgumentParser:
    """创建 rollbot 命令行解析器。"""
    parser = _CliParser(
        prog="rollbot.py",
        description="学习用自动轮询签到工具：每 A 秒检查进行中签到，人数达到 B% 时自动签到",
        epilog=(
            "示例：\n"
            "  python3 -B rollbot.py -i 5 -t 50\n"
            "  python3 -B rollbot.py -i 3 -t 60% --course-id 110405 --dry-run\n"
            "  python3 -B rollbot.py --show-browser -i 5 -t 40"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "-i",
        "--interval",
        type=parse_interval,
        default=None,
        metavar="秒",
        help="参数 A：轮询间隔秒数（支持小数，例如 5 或 2.5）",
    )
    parser.add_argument(
        "-t",
        "--threshold",
        type=parse_threshold,
        default=None,
        metavar="百分比",
        help="参数 B：触发签到的人数比例阈值 0~100（支持 50 或 50%%）",
    )
    parser.add_argument(
        "--course-id",
        type=parse_positive_id,
        default=None,
        metavar="ID",
        help="仅监控指定真实课程 ID，默认监控全部课程",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="演练模式：人数达到 B%% 时仅打印判定与模拟结果，不发送真实签到请求",
    )
    parser.add_argument(
        "--config-dir",
        default=None,
        metavar="目录",
        help="account.json 所在目录，默认读取程序同目录",
    )
    parser.add_argument(
        "--browser",
        default=None,
        metavar="路径",
        help="手动指定 Chrome 或 Chromium 可执行文件路径",
    )
    parser.add_argument(
        "--show-browser",
        action="store_true",
        help="显示浏览器窗口以便完成学校验证码或额外认证",
    )
    parser.add_argument(
        "--auth-backend",
        choices=("auto", "chrome", "playwright"),
        default="auto",
        help="登录浏览器驱动后端（默认 auto，优先本机 Chrome CDP）",
    )
    parser.add_argument(
        "--max-polls",
        type=parse_positive_int,
        default=None,
        metavar="次数",
        help="最多轮询次数，到达后自动退出（默认持续运行直至 Ctrl+C）",
    )
    return parser


def _prompt_parameter(
    prompt_text: str,
    converter: Callable[[str], Any],
    *,
    input_fn: Callable[[str], str],
    log_fn: Callable[[str], None],
) -> Any:
    while True:
        raw = input_fn(prompt_text)
        try:
            return converter(raw)
        except argparse.ArgumentTypeError as error:
            log_fn(f"[WARN] {error}")


def _print_summary(log_fn: Callable[[str], None], stats: BotStats, elapsed_seconds: float) -> None:
    log_fn(
        "\n[INFO] 运行统计："
        f"轮询 {stats.poll_count} 次 | 用时 {elapsed_seconds:.1f}s | "
        f"成功签到 {stats.submitted_count} | 演练命中 {stats.dry_run_count} | "
        f"已签跳过 {stats.already_signed_count} | 待确认 {stats.uncertain_count} | "
        f"未通过 {stats.failed_count} | 不支持跳过 {stats.skipped_unsupported_count} | "
        f"重登 {stats.relogin_count} 次"
    )


def main(
    argv: Sequence[str] | None = None,
    *,
    login_fn: Callable[..., Any] | None = None,
    load_account_fn: Callable[[Any], Any] | None = None,
    resolve_account_path_fn: Callable[[str | None], Any] | None = None,
    input_fn: Callable[[str], str] = input,
    stdin_isatty: Callable[[], bool] | None = None,
    out_stream: Any = None,
    wait_fn: Callable[[float], Any] | None = None,
) -> int:
    """CLI 主入口，返回进程退出码（0 成功，1 业务错误，2 参数错误，130 中断）。"""
    log = make_terminal_logger(out_stream)
    parser = create_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exit_exc:
        code = exit_exc.code
        return int(code) if isinstance(code, int) else 0
    except ValueError as error:
        log(f"[ERROR] {error}")
        log("使用 --help 查看参数说明")
        return 2

    if args.config_dir is not None and not args.config_dir.strip():
        log("[ERROR] --config-dir 参数不能为空")
        return 2

    is_tty = (
        stdin_isatty()
        if stdin_isatty is not None
        else (sys.stdin is not None and sys.stdin.isatty())
    )

    interval = args.interval
    threshold = args.threshold

    if interval is None or threshold is None:
        if not is_tty:
            log("[ERROR] 非交互模式下必须同时提供 -i/--interval (A) 和 -t/--threshold (B)")
            return 2
        try:
            if interval is None:
                interval = _prompt_parameter(
                    "请输入参数 A（轮询间隔秒数，例如 5）：",
                    parse_interval,
                    input_fn=input_fn,
                    log_fn=log,
                )
            if threshold is None:
                threshold = _prompt_parameter(
                    "请输入参数 B（触发签到的人数百分比 0~100，例如 50 或 50%）：",
                    parse_threshold,
                    input_fn=input_fn,
                    log_fn=log,
                )
        except (KeyboardInterrupt, EOFError):
            log("\n[INFO] 已取消启动")
            return 130

    if interval < 1.0:
        log(f"[WARN] 轮询间隔 {interval:g} 秒较短，请注意控制频率避免对学校服务器造成压力")

    resolve_fn = resolve_account_path_fn or resolve_account_path
    load_fn = load_account_fn or load_account
    auth_login = login_fn or default_login

    try:
        account_path = resolve_fn(args.config_dir)
        account = load_fn(account_path)
    except AccountConfigError as error:
        log(f"[ERROR] {error}")
        return 1

    def _do_login():
        return auth_login(
            account,
            browser_path=args.browser,
            show_browser=args.show_browser,
            backend=args.auth_backend,
            log=log,
        )

    try:
        session = _do_login()
    except KeyboardInterrupt:
        log("\n[INFO] 登录已取消")
        return 130
    except RollbotError as error:
        log(f"[ERROR] {error}")
        return 1

    threshold_str = f"{threshold:.2f}".rstrip("0").rstrip(".") or "0"
    mode_str = "演练模式（不发送真实签到）" if args.dry_run else "自动签到模式"
    scope_str = f"课程 ID {args.course_id}" if args.course_id else "全部课程"
    log(
        f"[INFO] rollbot 启动 | {mode_str} | 监控范围: {scope_str} | "
        f"参数 A = {interval:g}s | 参数 B = {threshold_str}% | 按 Ctrl+C 退出"
    )

    stop_event = threading.Event()
    interrupted = False

    def _handle_signal(_signum: int, _frame: Any) -> None:
        nonlocal interrupted
        interrupted = True
        stop_event.set()

    installed_handlers: list[tuple[int, Any]] = []
    if threading.current_thread() is threading.main_thread():
        for sig_name in ("SIGINT", "SIGTERM"):
            sig = getattr(signal, sig_name, None)
            if sig is not None:
                prev = signal.getsignal(sig)
                signal.signal(sig, _handle_signal)
                installed_handlers.append((sig, prev))

    config = BotConfig(
        interval_seconds=interval,
        threshold_percent=threshold,
        course_id=args.course_id,
        dry_run=args.dry_run,
        max_polls=args.max_polls,
    )
    engine = RollBotEngine(
        client=session.client,
        profile=session.profile,
        config=config,
        relogin=_do_login,
        log=log,
        wait=wait_fn,
    )

    started = time.monotonic()
    try:
        stats = engine.run(stop_event=stop_event)
    except KeyboardInterrupt:
        interrupted = True
        stats = engine.stats
    except RollbotError as error:
        log(f"[ERROR] {error}")
        _print_summary(log, engine.stats, time.monotonic() - started)
        return 1
    finally:
        for sig, prev in installed_handlers:
            signal.signal(sig, prev)

    elapsed = time.monotonic() - started
    if interrupted:
        log("\n[INFO] 收到中断信号，正在优雅退出...")
    _print_summary(log, stats, elapsed)
    return 130 if interrupted else 0
