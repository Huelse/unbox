"""密码会话。

硬性规则（README §2）：**密码只存内存**，不写盘、不写日志、不进 SQLite。
进程重启后全部失效，用户需要重新输入——这是刻意的取舍，不做持久化。

前端拿到的是 ``password_token``（随机不可猜），后续请求只带 token；
真实密码只在服务进程内存里，并按 uid + 压缩包路径隔离。
"""

from __future__ import annotations

import secrets
import threading
import time
from typing import Dict, NamedTuple, Optional

#: 会话闲置多久后回收（秒）。解压大包可能很久，取 2 小时。
TTL = 2 * 60 * 60
#: 单用户最多保留多少条密码会话，防止无限增长
MAX_PER_USER = 64


class _Entry(NamedTuple):
    uid: str
    archive_path: str
    password: str
    created_at: float


class PasswordSessions:
    """token -> 密码 的内存映射。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: Dict[str, _Entry] = {}

    def issue(self, uid: str, archive_path: str, password: str) -> str:
        """登记一个已验证通过的密码，返回 token。"""
        token = secrets.token_urlsafe(24)
        with self._lock:
            self._prune_locked(uid)
            self._entries[token] = _Entry(uid, archive_path, password, time.monotonic())
        return token

    def resolve(self, uid: str, archive_path: str, token: Optional[str]) -> Optional[str]:
        """取回密码。token 与 uid、压缩包路径三者都要对上，否则视为无效。"""
        if not token:
            return None
        with self._lock:
            entry = self._entries.get(token)
            if entry is None:
                return None
            if entry.uid != uid or entry.archive_path != archive_path:
                return None
            if time.monotonic() - entry.created_at > TTL:
                self._entries.pop(token, None)
                return None
            return entry.password

    def revoke(self, token: str) -> None:
        with self._lock:
            self._entries.pop(token, None)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def _prune_locked(self, uid: str) -> None:
        now = time.monotonic()
        expired = [t for t, e in self._entries.items() if now - e.created_at > TTL]
        for token in expired:
            self._entries.pop(token, None)

        owned = sorted(
            ((t, e) for t, e in self._entries.items() if e.uid == uid),
            key=lambda pair: pair[1].created_at,
        )
        while len(owned) >= MAX_PER_USER:
            token, _ = owned.pop(0)
            self._entries.pop(token, None)
