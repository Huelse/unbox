"""安装/配置向导收集到的设置。

飞牛把向导字段原样注入为环境变量（字段名不带 ``TRIM_`` 前缀），因此这里**每次读取
都从环境变量现取**——配置向导提交后 ``cmd/config_callback`` 会重启服务，新值随之生效。
"""

from __future__ import annotations

import os

from .engines.base import CONFLICT_POLICIES, CONFLICT_RENAME

#: 并发解压任务数的上下限
MIN_WORKERS = 1
MAX_WORKERS = 8
DEFAULT_WORKERS = 2


def workers() -> int:
    """同时执行的解压任务数（``wizard_workers``）。

    默认 2：机械盘上再多只会让磁头来回寻道，吞吐反而下降。
    """
    raw = os.environ.get("wizard_workers") or os.environ.get("UNBOX_WORKERS")
    try:
        value = int(raw) if raw else DEFAULT_WORKERS
    except ValueError:
        value = DEFAULT_WORKERS
    return max(MIN_WORKERS, min(MAX_WORKERS, value))


def default_conflict() -> str:
    """同名文件的默认处理方式（``wizard_conflict``）。"""
    value = (os.environ.get("wizard_conflict") or "").strip().lower()
    return value if value in CONFLICT_POLICIES else CONFLICT_RENAME


def to_dict() -> dict:
    return {"workers": workers(), "default_conflict": default_conflict()}
