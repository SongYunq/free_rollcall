"""独立学习工具 rollbot 的命令行脚本入口。"""

from __future__ import annotations

import sys

from rollbot.cli import main


if __name__ == "__main__":
    sys.exit(main())
