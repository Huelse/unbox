"""应用装配：把各服务组装成一个可被 HTTP 层调用的对象。

服务采用**惰性构造**：SQLite 缓存、任务队列等在首次用到时才初始化，
这样 ``--check`` 这类只做自检的启动路径不会白白建库。
"""

from __future__ import annotations

import threading
from typing import Optional

from . import capabilities, paths
from .log import get as get_logger
from .router import Router

log = get_logger("app")


class Application:
    """进程内的服务容器。"""

    def __init__(self, gateway_prefix: Optional[str] = None) -> None:
        self.gateway_prefix = gateway_prefix or paths.GATEWAY_PREFIX
        self.router = Router(self.gateway_prefix)
        self._lock = threading.Lock()
        self._capabilities: Optional[capabilities.Capabilities] = None
        self._cache = None
        self._tasks = None
        self._sessions = None

        from . import api  # 延迟导入，避免与 api 模块循环引用

        api.register(self.router, self)
        log.debug("已注册路由：%s", ", ".join(self.router.templates()))

    @property
    def capabilities(self) -> capabilities.Capabilities:
        if self._capabilities is None:
            self._capabilities = capabilities.get()
        return self._capabilities

    @property
    def cache(self):
        """压缩包目录索引缓存（SQLite）。"""
        if self._cache is None:
            with self._lock:
                if self._cache is None:
                    from .cache import IndexCache

                    self._cache = IndexCache(paths.DB_PATH)
        return self._cache

    @property
    def sessions(self):
        """密码会话（仅内存，进程重启即失效）。"""
        if self._sessions is None:
            with self._lock:
                if self._sessions is None:
                    from .sessions import PasswordSessions

                    self._sessions = PasswordSessions()
        return self._sessions

    @property
    def tasks(self):
        """解压任务管理器。"""
        if self._tasks is None:
            with self._lock:
                if self._tasks is None:
                    from .tasks import TaskManager

                    self._tasks = TaskManager(self)
        return self._tasks

    def startup(self) -> None:
        """服务启动时执行：建目录、探测能力、清理上次遗留的临时文件。"""
        paths.ensure_runtime_dirs()
        self.capabilities  # 触发探测，把结果写进日志
        self.cache.startup()

        from . import archive

        archive.cleanup_nested_cache()  # 清扫上次进程遗留的嵌套包物化文件
        self.tasks.startup()

    def shutdown(self, timeout: float = 8.0) -> None:
        """优雅停止：任务标记为「已中断」并落库，必须在超时内返回。

        ``cmd/main stop`` 只等 10 秒，超时会被应用中心判定为停止失败，
        因此这里的超时预算要留出余量（README §附录 A.2）。
        """
        if self._tasks is not None:
            self._tasks.shutdown(timeout=timeout)
        if self._cache is not None:
            self._cache.close()
        if self._sessions is not None:
            self._sessions.clear()
