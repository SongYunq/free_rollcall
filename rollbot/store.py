"""本地账号配置定位、模板初始化与安全读取。"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path


MAX_ACCOUNT_FILE_BYTES = 65536
_TEMPLATE_CONTENT = '{\n  "username": "",\n  "password": ""\n}\n'


class AccountConfigError(Exception):
    """账号配置缺失或无效错误，错误信息不包含敏感凭证。"""


@dataclass(frozen=True)
class Account:
    """登录使用的账号与密码。"""

    username: str
    password: str


def resolve_account_path(
    config_dir: str | None = None,
    base_file: Path | None = None,
) -> Path:
    """解析 account.json 路径；默认位于 rollbot.py 同目录（仓库根目录）。"""
    if config_dir is not None and config_dir.strip():
        return Path(config_dir).expanduser().resolve() / "account.json"
    if base_file is not None:
        return Path(base_file).resolve().parent / "account.json"
    return Path(__file__).resolve().parent.parent / "account.json"


def _create_template(path: Path) -> None:
    """仅在文件缺失时原子创建空白模板，绝不覆盖已有配置。"""
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise
    except OSError as error:
        raise AccountConfigError(f"无法创建账号文件，请手动创建：{path}") from error

    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(_TEMPLATE_CONTENT)
    except OSError as error:
        raise AccountConfigError(f"无法写入空白账号模板，请检查：{path}") from error


def load_account(path: Path) -> Account:
    """读取并校验账号文件；缺失时创建空白模板并提示填写。"""
    target = Path(path)
    try:
        with target.open("rb") as handle:
            raw = handle.read(MAX_ACCOUNT_FILE_BYTES + 1)
    except FileNotFoundError:
        try:
            _create_template(target)
        except FileExistsError:
            return load_account(target)
        raise AccountConfigError(
            f"已创建空白账号文件，请填写 username 和 password 后重新运行：{target}"
        ) from None
    except OSError as error:
        raise AccountConfigError(f"无法读取账号文件：{target}") from error

    if len(raw) > MAX_ACCOUNT_FILE_BYTES:
        raise AccountConfigError(f"账号文件过大，请检查：{target}")

    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise AccountConfigError(f"账号文件格式有误，请检查 JSON 语法：{target}") from None

    if not isinstance(data, dict):
        raise AccountConfigError(
            f"账号文件格式有误，根对象必须为 JSON 字典：{target}"
        )

    username = data.get("username")
    password = data.get("password")
    if not isinstance(username, str) or not isinstance(password, str):
        raise AccountConfigError(
            f"账号文件格式有误，username 和 password 必须为字符串：{target}"
        )

    cleaned_username = username.strip()
    if not cleaned_username or not password:
        raise AccountConfigError(
            f"请在账号文件填写 username 和 password：{target}"
        )

    return Account(username=cleaned_username, password=password)
