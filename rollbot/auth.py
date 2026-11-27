"""纯标准库 Chrome CDP 认证驱动与学校统一认证状态机（支持 Playwright 可选回退）。"""

from __future__ import annotations

import base64
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable, Protocol
import urllib.error
import urllib.parse
import urllib.request

from .client import BASE_URL, TronclassClient
from .models import Profile, RollbotError, SessionExpiredError


IDENTITY_ORIGIN = "https://ids.xmu.edu.cn"
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _ignore_log(_message: str) -> None:
    """默认静默日志回调。"""


class AuthError(RollbotError):
    """浏览器启动、登录认证或身份核验失败。"""


@dataclass(frozen=True)
class AuthSession:
    """已完成身份核验的会话对象。"""

    profile: Profile
    client: TronclassClient


class BrowserDriver(Protocol):
    """最小浏览器驱动抽象，便于离线测试认证状态机。"""

    def navigate(self, url: str) -> None: ...

    def location(self) -> str: ...

    def evaluate(self, script: str) -> Any: ...

    def cookies(self, url: str) -> list[dict[str, Any]]: ...


class LoopbackWebSocket:
    """纯标准库 RFC 6455 客户端，仅允许连接本地回环地址用于 CDP 通信。"""

    def __init__(self, ws_url: str, *, timeout: float = 15.0) -> None:
        parsed = urllib.parse.urlparse(ws_url)
        host = (parsed.hostname or "").lower()
        if parsed.scheme != "ws" or host not in _LOOPBACK_HOSTS:
            raise AuthError("CDP WebSocket 地址必须为本机回环地址")
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        self._sock = socket.create_connection((host, port), timeout=timeout)
        self._sock.settimeout(timeout)
        self._buffer = bytearray()
        try:
            self._handshake(host, port, path)
        except Exception:
            self.close()
            raise

    def _recv_into_buffer(self, min_bytes: int) -> None:
        while len(self._buffer) < min_bytes:
            chunk = self._sock.recv(65536)
            if not chunk:
                raise ConnectionError("CDP WebSocket 连接已关闭")
            self._buffer.extend(chunk)

    def _read_exact(self, size: int) -> bytes:
        self._recv_into_buffer(size)
        data = bytes(self._buffer[:size])
        del self._buffer[:size]
        return data

    def _handshake(self, host: str, port: int, path: str) -> None:
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        request = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "\r\n"
        )
        self._sock.sendall(request.encode("ascii"))

        while b"\r\n\r\n" not in self._buffer:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise AuthError("CDP WebSocket 握手未收到完整响应")
            self._buffer.extend(chunk)
            if len(self._buffer) > 65536:
                raise AuthError("CDP WebSocket 握手响应头过大")

        header_end = self._buffer.index(b"\r\n\r\n")
        header_bytes = bytes(self._buffer[:header_end])
        del self._buffer[: header_end + 4]

        lines = header_bytes.decode("latin-1").split("\r\n")
        if not lines or " 101 " not in lines[0]:
            raise AuthError("CDP WebSocket 握手未返回 101 Switching Protocols")

        headers: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                name, value = line.split(":", 1)
                headers[name.strip().lower()] = value.strip()

        expected_accept = base64.b64encode(
            hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()
        ).decode("ascii")
        if headers.get("sec-websocket-accept") != expected_accept:
            raise AuthError("CDP WebSocket 握手校验失败")

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        length = len(payload)
        header = bytearray([0x80 | (opcode & 0x0F)])
        if length < 126:
            header.append(0x80 | length)
        elif length <= 0xFFFF:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))

        mask = os.urandom(4)
        header.extend(mask)
        masked_payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked_payload)

    def send_text(self, text: str) -> None:
        """发送文本帧。"""
        self._send_frame(0x1, text.encode("utf-8"))

    def _read_single_frame(self) -> tuple[bool, int, bytes]:
        b1, b2 = self._read_exact(2)
        fin = bool(b1 & 0x80)
        opcode = b1 & 0x0F
        masked = bool(b2 & 0x80)
        length = b2 & 0x7F
        if length == 126:
            (length,) = struct.unpack("!H", self._read_exact(2))
        elif length == 127:
            (length,) = struct.unpack("!Q", self._read_exact(8))
        mask = self._read_exact(4) if masked else b""
        payload = self._read_exact(length)
        if masked:
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        return fin, opcode, payload

    def recv_text(self) -> str:
        """读取完整文本消息，自动重组分片并响应 Ping。"""
        fragments: list[bytes] = []
        message_opcode: int | None = None
        while True:
            fin, opcode, payload = self._read_single_frame()
            if opcode == 0x9:  # Ping -> Pong
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:  # Pong
                continue
            if opcode == 0x8:  # Close
                try:
                    self._send_frame(0x8, payload[:2])
                except OSError:
                    pass
                raise ConnectionError("CDP WebSocket 已关闭")

            if opcode != 0x0:
                message_opcode = opcode
                fragments = [payload]
            else:
                if message_opcode is None:
                    raise AuthError("收到未开始的 WebSocket 延续帧")
                fragments.append(payload)

            if fin:
                data = b"".join(fragments)
                return data.decode("utf-8")

    def close(self) -> None:
        """关闭底层 socket。"""
        try:
            self._sock.close()
        except OSError:
            pass


def find_chrome_binary(explicit_path: str | None = None) -> str | None:
    """定位本机 Chrome / Chromium 可执行文件。"""
    if explicit_path is not None and explicit_path.strip():
        candidate = explicit_path.strip()
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
        resolved = shutil.which(candidate)
        if resolved:
            return resolved
        raise AuthError(f"指定的浏览器可执行文件不可用：{candidate}")

    candidates = [
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
    ]
    if os.name == "nt":
        for env_key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            base = os.environ.get(env_key)
            if base:
                candidates.extend(
                    [
                        os.path.join(base, "Google", "Chrome", "Application", "chrome.exe"),
                        os.path.join(base, "Chromium", "Application", "chrome.exe"),
                        os.path.join(base, "Microsoft", "Edge", "Application", "msedge.exe"),
                    ]
                )

    for path in candidates:
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path

    for name in (
        "google-chrome",
        "google-chrome-stable",
        "chromium",
        "chromium-browser",
        "microsoft-edge",
    ):
        found = shutil.which(name)
        if found:
            return found
    return None


def _loopback_http_json(url: str, *, method: str = "GET", timeout: float = 5.0) -> Any:
    """绕过系统代理请求本机 CDP HTTP 端点。"""
    parsed = urllib.parse.urlparse(url)
    if (parsed.hostname or "").lower() not in _LOOPBACK_HOSTS:
        raise AuthError("只允许访问本机回环调试端口")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, method=method)
    with opener.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


class ChromeCDPDriver:
    """通过临时用户目录与 Chrome DevTools Protocol 控制本机浏览器的驱动。"""

    def __init__(
        self,
        chrome_path: str,
        *,
        show_browser: bool = False,
        startup_timeout: float = 15.0,
    ) -> None:
        self._chrome_path = chrome_path
        self._show_browser = show_browser
        self._startup_timeout = startup_timeout
        self._temp_dir: str | None = None
        self._proc: subprocess.Popen[str] | None = None
        self._ws: LoopbackWebSocket | None = None
        self._msg_id = 0
        self._stderr_port: int | None = None

    def __enter__(self) -> ChromeCDPDriver:
        self._temp_dir = tempfile.mkdtemp(prefix="rollbot-chrome-")
        args = [
            self._chrome_path,
            "--remote-debugging-port=0",
            f"--user-data-dir={self._temp_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-default-apps",
            "--disable-background-networking",
            "--lang=zh-CN",
        ]
        if not self._show_browser:
            args.append("--headless=new")
        args.append("about:blank")

        try:
            self._proc = subprocess.Popen(
                args,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
            )
        except OSError as error:
            self._cleanup()
            raise AuthError("无法启动 Chrome/Chromium 浏览器，请确认路径正确") from error

        try:
            self._start_stderr_reader()
            port = self._wait_for_debug_port()
            ws_url = self._resolve_page_ws_url(port)
            self._ws = LoopbackWebSocket(ws_url, timeout=15.0)
            self._cdp_call("Page.enable")
            self._cdp_call("Runtime.enable")
            self._cdp_call("Network.enable")
            return self
        except Exception:
            self._cleanup()
            raise

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self._cleanup()

    def _start_stderr_reader(self) -> None:
        if self._proc is None or self._proc.stderr is None:
            return
        stderr = self._proc.stderr

        def _drain() -> None:
            try:
                for line in stderr:
                    match = re.search(r"DevTools listening on ws://127\.0\.0\.1:(\d+)", line)
                    if match and self._stderr_port is None:
                        self._stderr_port = int(match.group(1))
            except OSError:
                pass

        thread = threading.Thread(target=_drain, daemon=True)
        thread.start()

    def _wait_for_debug_port(self) -> int:
        assert self._temp_dir is not None
        port_file = Path(self._temp_dir) / "DevToolsActivePort"
        deadline = time.monotonic() + self._startup_timeout
        while time.monotonic() < deadline:
            if self._proc is not None and self._proc.poll() is not None:
                raise AuthError("浏览器启动后意外退出，请检查 Chrome 环境或使用 --browser 指定")
            if self._stderr_port is not None:
                return self._stderr_port
            if port_file.is_file():
                try:
                    lines = port_file.read_text(encoding="utf-8").splitlines()
                    if lines and lines[0].strip().isdigit():
                        return int(lines[0].strip())
                except OSError:
                    pass
            time.sleep(0.05)
        raise AuthError("等待浏览器调试端口超时，请检查本机 Chrome 是否被拦截")

    def _resolve_page_ws_url(self, port: int) -> str:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            try:
                targets = _loopback_http_json(f"http://127.0.0.1:{port}/json/list")
                if isinstance(targets, list):
                    for target in targets:
                        if (
                            isinstance(target, dict)
                            and target.get("type") == "page"
                            and isinstance(target.get("webSocketDebuggerUrl"), str)
                        ):
                            return target["webSocketDebuggerUrl"]
                created = _loopback_http_json(
                    f"http://127.0.0.1:{port}/json/new?about:blank", method="PUT"
                )
                if isinstance(created, dict) and isinstance(created.get("webSocketDebuggerUrl"), str):
                    return created["webSocketDebuggerUrl"]
            except (urllib.error.URLError, TimeoutError, OSError, ValueError):
                pass
            time.sleep(0.1)
        raise AuthError("无法获取浏览器页面调试通道")

    def _cdp_call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if self._ws is None:
            raise AuthError("浏览器连接未初始化")
        self._msg_id += 1
        call_id = self._msg_id
        payload = {"id": call_id, "method": method, "params": params or {}}
        self._ws.send_text(json.dumps(payload))

        while True:
            raw = self._ws.recv_text()
            message = json.loads(raw)
            if not isinstance(message, dict):
                continue
            if message.get("id") != call_id:
                continue
            if "error" in message and message["error"]:
                err_msg = message["error"].get("message", "CDP 调用失败")
                raise AuthError(f"浏览器操作失败：{err_msg}")
            result = message.get("result")
            return result if isinstance(result, dict) else {}

    def navigate(self, url: str) -> None:
        self._cdp_call("Page.navigate", {"url": url})

    def location(self) -> str:
        value = self.evaluate("window.location.href")
        return value if isinstance(value, str) else ""

    def evaluate(self, script: str) -> Any:
        result = self._cdp_call(
            "Runtime.evaluate",
            {"expression": script, "returnByValue": True, "awaitPromise": False},
        )
        if "exceptionDetails" in result and result["exceptionDetails"]:
            raise AuthError("页面脚本执行中断")
        remote = result.get("result")
        if isinstance(remote, dict):
            return remote.get("value")
        return None

    def cookies(self, url: str) -> list[dict[str, Any]]:
        result = self._cdp_call("Network.getCookies", {"urls": [url]})
        rows = result.get("cookies")
        return rows if isinstance(rows, list) else []

    def _cleanup(self) -> None:
        if self._ws is not None:
            self._ws.close()
            self._ws = None
        if self._proc is not None:
            if self._proc.poll() is None:
                self._proc.terminate()
                try:
                    self._proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self._proc.kill()
                    self._proc.wait(timeout=3)
            self._proc = None
        if self._temp_dir is not None:
            shutil.rmtree(self._temp_dir, ignore_errors=True)
            self._temp_dir = None


class _PlaywrightDriver:
    """可选的 Playwright 同步浏览器回退驱动，仅在未找到 Chrome 且安装过 Playwright 时启用。"""

    def __init__(self, *, show_browser: bool = False) -> None:
        self._show_browser = show_browser
        self._pw_cm = None
        self._pw = None
        self._browser = None
        self._context = None
        self._page = None

    def __enter__(self) -> _PlaywrightDriver:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as error:
            raise AuthError("当前环境未安装 Playwright") from error

        self._pw_cm = sync_playwright()
        self._pw = self._pw_cm.__enter__()
        try:
            self._browser = self._pw.chromium.launch(headless=not self._show_browser)
            self._context = self._browser.new_context(locale="zh-CN")
            self._page = self._context.new_page()
            return self
        except Exception as error:
            self.__exit__(None, None, None)
            raise AuthError(
                "Playwright 浏览器启动失败，请确认已执行 python -m playwright install chromium"
            ) from error

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if self._browser is not None:
            try:
                self._browser.close()
            except Exception:
                pass
            self._browser = None
        if self._pw_cm is not None:
            try:
                self._pw_cm.__exit__(exc_type, exc_val, exc_tb)
            except Exception:
                pass
            self._pw_cm = None

    def navigate(self, url: str) -> None:
        assert self._page is not None
        self._page.goto(url, wait_until="domcontentloaded")

    def location(self) -> str:
        assert self._page is not None
        return self._page.url

    def evaluate(self, script: str) -> Any:
        assert self._page is not None
        return self._page.evaluate(script)

    def cookies(self, url: str) -> list[dict[str, Any]]:
        assert self._context is not None
        return self._context.cookies([url])


# 与 go-cli/internal/auth/auth.go 保持一致，仅观察页面认证状态，不修改站点自身认证逻辑。
_OBSERVE_SCRIPT = """(() => {
 const visible = e => e && e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden';
 const error = document.querySelector('#pwdFromId #showErrorTip');
 const text = visible(error) ? error.textContent.trim() : '';
 if (text) {
   if (/网络|超时|服务异常|系统异常|network|timeout|unavailable/i.test(text)) return 'error';
   if (/验证码|滑块|短信|动态码|验证身份|重置|禁用|锁定|captcha|locked/i.test(text)) return 'manual';
   if (/账号|帐号|用户|密码|认证失败|登录失败|不允许|非法|username|password|credential/i.test(text)) return 'invalid';
   return 'manual';
 }
 if (visible(document.querySelector('#pwdFromId #captcha')) ||
     document.querySelector('#sliderCaptchaDiv')?.children.length ||
     visible(document.querySelector('#dynamicCode'))) return 'manual';
 const warning = document.querySelector('#pwdFromId #showWarnTip');
 if (visible(warning) && warning.textContent.trim()) return 'manual';
 if (visible(document.querySelector('#pwdFromId #username')) && visible(document.querySelector('#pwdFromId #password'))) return 'ready';
 if (visible(document.querySelector('a[href*="type=userNameLogin"]'))) return 'switch';
 return 'waiting';
})()"""


def _credential_script(account_username: str, account_password: str, origin: str, *, submit: bool) -> str:
    username_json = json.dumps(account_username)
    password_json = json.dumps(account_password)
    origin_json = json.dumps(origin)
    submit_literal = "true" if submit else "false"
    return f"""(() => {{
 if (location.origin !== {origin_json}) return 'waiting';
 const u = document.querySelector('#pwdFromId #username');
 const p = document.querySelector('#pwdFromId #password');
 const button = document.querySelector('#pwdFromId #login_submit');
 if (!u || !p || !button) return 'waiting';
 const username = {username_json}, password = {password_json};
 for (const [el, value] of [[u, username], [p, password]]) {{
   el.focus(); el.value = value;
   el.dispatchEvent(new Event('input', {{bubbles:true}}));
   el.dispatchEvent(new Event('change', {{bubbles:true}})); el.blur();
 }}
 if (u.value !== username || p.value !== password ||
     (u.maxLength > 0 && username.length > u.maxLength) ||
     (p.maxLength > 0 && password.length > p.maxLength)) return 'truncated';
 if (!{submit_literal}) return 'filled';
 if (document.querySelector('#pwdFromId #captcha')?.getClientRects().length ||
     document.querySelector('#sliderCaptchaDiv')?.children.length) return 'manual';
 button.click(); return 'submitted';
}})()"""


def _is_authenticated_school_url(current_url: str, base_parts: urllib.parse.ParseResult) -> bool:
    parsed = urllib.parse.urlparse(current_url)
    return (
        parsed.scheme == base_parts.scheme
        and parsed.netloc == base_parts.netloc
        and parsed.path != "/login"
        and not parsed.path.startswith("/login/")
    )


def _is_identity_origin(current_url: str, auth_parts: urllib.parse.ParseResult) -> bool:
    parsed = urllib.parse.urlparse(current_url)
    return parsed.scheme == auth_parts.scheme and parsed.netloc == auth_parts.netloc


def authenticate_with_driver(
    driver: BrowserDriver,
    account: Any,
    client: TronclassClient,
    *,
    show_browser: bool = False,
    log: Callable[[str], None] = _ignore_log,
    now: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    school_url: str = BASE_URL,
    auth_origin: str = IDENTITY_ORIGIN,
) -> AuthSession:
    """使用学校自身统一认证页登录并核验 /api/profile 身份。"""
    if not account.username.strip() or not account.password:
        raise AuthError("请先在账号文件填写 username 和 password")

    log("[INFO] 加载统一身份认证页面")
    try:
        driver.navigate(school_url)
    except Exception as error:
        raise AuthError("浏览器启动或登录页面加载失败，请检查网络后重试") from error

    base_parts = urllib.parse.urlparse(school_url)
    auth_parts = urllib.parse.urlparse(auth_origin)
    total_limit = 240.0 if show_browser else 60.0
    started_at = now()
    phase_started = started_at

    submitted = False
    manual = False
    prefilled = False

    while True:
        if now() - started_at > total_limit:
            raise AuthError("登录超时，请检查网络或稍后重试")

        try:
            current_url = driver.location()
        except Exception as error:
            raise AuthError("登录未完成，浏览器已关闭或连接中断") from error

        if _is_authenticated_school_url(current_url, base_parts):
            try:
                cookies = driver.cookies(school_url)
            except Exception as error:
                raise AuthError("无法读取登录会话，请重试") from error
            client.set_cookies(cookies)
            try:
                profile = client.get_profile()
            except SessionExpiredError:
                pass
            else:
                if not profile.matches(account.username):
                    raise AuthError("登录账号与账号文件不一致，请确认配置后重试")
                log(f"[SUCCESS] 已通过用户资料接口确认登录身份：{profile.name} ({profile.account})")
                return AuthSession(profile=profile, client=client)

        if _is_identity_origin(current_url, auth_parts):
            try:
                state = driver.evaluate(_OBSERVE_SCRIPT)
            except Exception:
                state = "waiting"

            if state == "invalid" and submitted:
                raise AuthError("账号或密码错误，请修改账号文件后重新运行")
            if state == "error":
                raise AuthError("统一身份认证暂时不可用，请稍后重试")
            if state == "manual":
                if not show_browser:
                    raise AuthError(
                        "学校要求验证码或额外认证，请加 --show-browser 后在网页中完成验证；账号密码仍从文件读取"
                    )
                if not manual:
                    manual = True
                    phase_started = now()
                    log("[INFO] 请在浏览器完成学校要求的验证")
                if not prefilled and not submitted:
                    try:
                        outcome = driver.evaluate(
                            _credential_script(
                                account.username, account.password, auth_origin, submit=False
                            )
                        )
                    except Exception:
                        outcome = None
                    if outcome == "truncated":
                        raise AuthError("登录页面未接受完整账号或密码，请检查账号文件")
                    prefilled = outcome == "filled"
            elif state == "switch":
                if not submitted and not manual:
                    try:
                        driver.evaluate(
                            "document.querySelector('a[href*=\"type=userNameLogin\"]')?.click()"
                        )
                    except Exception:
                        pass
            elif state == "ready" and not submitted:
                script = _credential_script(
                    account.username, account.password, auth_origin, submit=True
                )
                try:
                    outcome = driver.evaluate(script)
                except Exception:
                    # 点击提交引发页面跳转可能销毁当前 JS 执行上下文，绝不盲目重试提交密码
                    submitted = True
                    phase_started = now()
                else:
                    if outcome == "submitted":
                        submitted = True
                        phase_started = now()
                        log("[INFO] 已提交文件中的账号密码，等待认证结果")
                    elif outcome == "truncated":
                        raise AuthError("登录页面未接受完整账号或密码，请检查账号文件")
                    elif outcome == "manual":
                        if not show_browser:
                            raise AuthError("学校要求额外认证，请加 --show-browser 后完成网页验证")
                        manual = True
                        phase_started = now()

        phase_limit = 180.0 if manual else 40.0
        if now() - phase_started > phase_limit:
            raise AuthError("登录等待超时，请检查网络或重新运行")
        sleep(0.25)


def _playwright_available() -> bool:
    try:
        import importlib.util

        return importlib.util.find_spec("playwright.sync_api") is not None
    except Exception:
        return False


def login(
    account: Any,
    *,
    base_url: str = BASE_URL,
    auth_origin: str = IDENTITY_ORIGIN,
    browser_path: str | None = None,
    show_browser: bool = False,
    backend: str = "auto",
    timeout: float = 15.0,
    log: Callable[[str], None] = _ignore_log,
) -> AuthSession:
    """登录畅课并返回包含核验身份与共享 HTTP 客户端的 AuthSession。"""
    if backend not in ("auto", "chrome", "playwright"):
        raise AuthError(f"不支持的认证后端：{backend}")

    client = TronclassClient(base_url=base_url, timeout=timeout)

    if backend in ("auto", "chrome"):
        chrome_bin = find_chrome_binary(browser_path)
        if chrome_bin is not None:
            with ChromeCDPDriver(chrome_bin, show_browser=show_browser) as driver:
                return authenticate_with_driver(
                    driver,
                    account,
                    client,
                    show_browser=show_browser,
                    log=log,
                    school_url=base_url,
                    auth_origin=auth_origin,
                )
        if backend == "chrome":
            raise AuthError("未找到 Chrome 或 Chromium 浏览器，请安装 Chrome 或用 --browser 指定路径")

    if backend in ("auto", "playwright"):
        if _playwright_available():
            with _PlaywrightDriver(show_browser=show_browser) as driver:
                return authenticate_with_driver(
                    driver,
                    account,
                    client,
                    show_browser=show_browser,
                    log=log,
                    school_url=base_url,
                    auth_origin=auth_origin,
                )
        if backend == "playwright":
            raise AuthError("当前 Python 环境未安装 Playwright")

    raise AuthError("未找到可用的 Chrome/Chromium 或 Playwright 浏览器，请安装 Chrome 或使用 --browser 指定路径")
