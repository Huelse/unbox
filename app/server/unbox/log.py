"""日志初始化。

- 输出到 ``TRIM_PKGVAR/logs/unbox.log``，按大小轮转（5MB × 5）；
- 同时输出到 stderr，便于 ``cmd/main`` 把启动错误写进 ``TRIM_PKGVAR/app.log``；
- **禁止**记录密码与用户文件内容；涉及用户路径时只记录路径本身，不记录内容。
"""

from __future__ import annotations

import logging
import logging.handlers
import os
import sys
from typing import Optional

from . import paths

_CONFIGURED = False
_FORMAT = "%(asctime)s %(levelname)-7s [%(name)s] %(message)s"


def setup(level: str = "INFO") -> None:
    """初始化根 logger，可重复调用（幂等）。"""
    global _CONFIGURED
    if _CONFIGURED:
        return

    root = logging.getLogger("unbox")
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    root.propagate = False

    formatter = logging.Formatter(_FORMAT)

    stderr = logging.StreamHandler(sys.stderr)
    stderr.setFormatter(formatter)
    root.addHandler(stderr)

    try:
        os.makedirs(paths.LOG_DIR, mode=0o750, exist_ok=True)
        file_handler = logging.handlers.RotatingFileHandler(
            os.path.join(paths.LOG_DIR, "unbox.log"),
            maxBytes=5 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        root.addHandler(file_handler)
    except OSError as exc:  # 日志目录不可写不应导致服务起不来
        root.warning("日志文件不可用，仅输出到 stderr: %s", exc)

    _CONFIGURED = True


def get(name: Optional[str] = None) -> logging.Logger:
    """取得 ``unbox`` 命名空间下的 logger。"""
    return logging.getLogger("unbox" if not name else "unbox.%s" % name)
