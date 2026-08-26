"""让 tests/ 能直接 import unbox 包（无需安装）。"""

import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SERVER = os.path.join(_ROOT, "app", "server")
if _SERVER not in sys.path:
    sys.path.insert(0, _SERVER)
