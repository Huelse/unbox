#!/usr/bin/env python3
"""Unbox 服务进程入口。

由 ``cmd/main`` 以 ``python3 server.py`` 拉起（生产模式监听 Unix Socket），
本地开发用 ``python3 server.py --port 8080``。

保持 Python 3.11 兼容：不使用 3.12 独有语法（README §2.1）。
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from unbox.server import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
