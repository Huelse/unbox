"""压缩包目录索引缓存（SQLite）。

列出一个几万条目的压缩包要完整扫一遍中央目录，7z 固实包更慢。缓存把「一次扫描
结果」按 ``realpath + mtime + size`` 的指纹存起来，文件一改指纹就变，天然免于失效
问题。

同时承担任务元数据的持久化（:mod:`unbox.tasks` 使用），因此库文件在两处共用一个
连接池。SQLite 在多线程下用 ``check_same_thread=False`` + 单锁串行化写入即可，
本应用的写入频率远达不到需要 WAL 之外优化的程度。
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
import zlib
from typing import Any, Optional

from .log import get as get_logger

log = get_logger("cache")

#: 目录索引最多保留多少条，超出按最近使用时间淘汰（README §9）
MAX_ENTRIES = 200
#: 单条索引压缩后的体积上限（8 MiB）。超大包的完整索引不入库，只走实时扫描。
MAX_BLOB_SIZE = 8 * 1024 * 1024

_SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS archive_index (
    key         TEXT PRIMARY KEY,
    json        BLOB NOT NULL,
    created_at  REAL NOT NULL,
    accessed_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
    id           TEXT PRIMARY KEY,
    uid          TEXT NOT NULL,
    archive_path TEXT NOT NULL,
    dest         TEXT NOT NULL,
    params       TEXT NOT NULL,
    state        TEXT NOT NULL,
    progress     REAL NOT NULL DEFAULT 0,
    total_bytes  INTEGER NOT NULL DEFAULT 0,
    done_bytes   INTEGER NOT NULL DEFAULT 0,
    total_files  INTEGER NOT NULL DEFAULT 0,
    done_files   INTEGER NOT NULL DEFAULT 0,
    error_code   TEXT,
    error_msg    TEXT,
    warnings     TEXT NOT NULL DEFAULT '[]',
    created_at   REAL NOT NULL,
    updated_at   REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tasks_uid ON tasks(uid, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_index_accessed ON archive_index(accessed_at);
"""


def fingerprint(path: str) -> Optional[str]:
    """按 ``realpath + mtime + size`` 生成缓存键；文件不存在返回 ``None``。"""
    try:
        stat_result = os.stat(path)
    except OSError:
        return None
    raw = "%s|%d|%d" % (os.path.realpath(path), int(stat_result.st_mtime), stat_result.st_size)
    return hashlib.sha1(raw.encode("utf-8", "surrogateescape")).hexdigest()


class IndexCache:
    """SQLite 支持的目录索引缓存 + 任务元数据存储。"""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self._lock = threading.RLock()
        self._conn: Optional[sqlite3.Connection] = None

    # -- 生命周期 -----------------------------------------------------------

    def startup(self) -> None:
        os.makedirs(os.path.dirname(self.db_path), mode=0o750, exist_ok=True)
        with self._lock:
            self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.executescript(_SCHEMA)
            self._migrate_locked()
            self._conn.commit()
        log.info("索引缓存就绪：%s", self.db_path)

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def _migrate_locked(self) -> None:
        """schema 版本迁移。当前只有 v1，占位保证升级时有落点。"""
        assert self._conn is not None
        row = self._conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        current = int(row["value"]) if row else 0
        if current == _SCHEMA_VERSION:
            return
        if current > _SCHEMA_VERSION:
            log.warning("数据库 schema 版本 %d 高于本程序的 %d，按只读兼容处理", current, _SCHEMA_VERSION)
            return
        self._conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)",
            (str(_SCHEMA_VERSION),),
        )
        log.info("数据库 schema 已迁移到 v%d", _SCHEMA_VERSION)

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self.startup()
        assert self._conn is not None
        return self._conn

    @property
    def lock(self) -> threading.RLock:
        return self._lock

    # -- 目录索引 -----------------------------------------------------------

    def get(self, key: str) -> Optional[Any]:
        """命中返回反序列化后的索引，未命中返回 ``None``。"""
        if not key:
            return None
        with self._lock:
            row = self.conn.execute(
                "SELECT json FROM archive_index WHERE key = ?", (key,)
            ).fetchone()
            if row is None:
                return None
            self.conn.execute(
                "UPDATE archive_index SET accessed_at = ? WHERE key = ?", (time.time(), key)
            )
            self.conn.commit()
        try:
            return json.loads(zlib.decompress(row["json"]).decode("utf-8"))
        except (zlib.error, UnicodeDecodeError, json.JSONDecodeError):
            log.warning("缓存条目 %s 已损坏，丢弃", key)
            self.delete(key)
            return None

    def put(self, key: str, value: Any) -> None:
        """写入索引。序列化后超过上限的直接跳过缓存（不影响功能，只是每次重扫）。"""
        if not key:
            return
        blob = zlib.compress(json.dumps(value, ensure_ascii=False).encode("utf-8"), 6)
        if len(blob) > MAX_BLOB_SIZE:
            log.info("索引体积 %d 超过上限，跳过缓存", len(blob))
            return
        now = time.time()
        with self._lock:
            self.conn.execute(
                "INSERT OR REPLACE INTO archive_index(key, json, created_at, accessed_at)"
                " VALUES(?, ?, ?, ?)",
                (key, blob, now, now),
            )
            self._evict_locked()
            self.conn.commit()

    def delete(self, key: str) -> None:
        with self._lock:
            self.conn.execute("DELETE FROM archive_index WHERE key = ?", (key,))
            self.conn.commit()

    def clear(self) -> None:
        with self._lock:
            self.conn.execute("DELETE FROM archive_index")
            self.conn.commit()

    def _evict_locked(self) -> None:
        """LRU 淘汰到 :data:`MAX_ENTRIES` 条以内。"""
        row = self.conn.execute("SELECT COUNT(*) AS n FROM archive_index").fetchone()
        overflow = int(row["n"]) - MAX_ENTRIES
        if overflow > 0:
            self.conn.execute(
                "DELETE FROM archive_index WHERE key IN ("
                " SELECT key FROM archive_index ORDER BY accessed_at ASC LIMIT ?)",
                (overflow,),
            )
