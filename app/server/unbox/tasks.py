"""解压任务队列。

设计约束（README §8 + §附录 A.2）：

- ``threading`` + :class:`queue.Queue`，worker 默认 2 —— 机械盘上并发解压只会
  让磁头来回寻道，吞吐反而下降；
- 任务元数据落 SQLite，**密码绝不落库**（只按 token 从内存会话里现取）；
- ``cmd/main stop`` 只等 10 秒，超时会被应用中心判定为「停止失败」。因此
  :meth:`TaskManager.shutdown` 必须在预算内返回：给运行中的任务发取消信号、
  等一小段时间，然后把没停下来的标记为 ``interrupted`` 落库并直接返回；
- 重启后把上次遗留的 ``running`` 任务改写成 ``interrupted``，界面上如实显示
  「已中断」，而不是永远转圈。
"""

from __future__ import annotations

import json
import os
import queue
import threading
import time
import uuid
from typing import Any, Dict, List, Optional, Sequence

from . import archive, security
from .auth import GatewayUser
from .engines.base import CONFLICT_POLICIES, CONFLICT_SKIP, ExtractionContext
from .errors import AppError, BadRequest, Canceled, Forbidden, NotFound
from .log import get as get_logger

log = get_logger("tasks")

#: 任务状态机
STATE_PENDING = "pending"
STATE_RUNNING = "running"
STATE_DONE = "done"
STATE_FAILED = "failed"
STATE_CANCELED = "canceled"
STATE_BOMB = "bomb_suspected"
STATE_INTERRUPTED = "interrupted"

TERMINAL_STATES = (STATE_DONE, STATE_FAILED, STATE_CANCELED, STATE_BOMB, STATE_INTERRUPTED)

#: 默认并发数，可由安装向导的 ``wizard_workers`` 覆盖
DEFAULT_WORKERS = 2
MAX_WORKERS = 8

#: 单用户保留的历史任务条数，超出按时间淘汰
HISTORY_LIMIT = 100

#: 队列上限，防止用户狂点提交把内存占满
QUEUE_LIMIT = 256


def _worker_count() -> int:
    raw = os.environ.get("wizard_workers") or os.environ.get("UNBOX_WORKERS")
    try:
        count = int(raw) if raw else DEFAULT_WORKERS
    except ValueError:
        count = DEFAULT_WORKERS
    return max(1, min(MAX_WORKERS, count))


class Task:
    """一个解压任务的内存表示。"""

    __slots__ = (
        "id", "uid", "archive_path", "dest", "params", "state", "error_code",
        "error_msg", "warnings", "blocked", "created_at", "updated_at",
        "total_bytes", "done_bytes", "total_files", "done_files", "current_entry",
        "cancel_event", "context",
    )

    def __init__(self, uid: str, archive_path: str, dest: str, params: Dict[str, Any]) -> None:
        self.id = uuid.uuid4().hex
        self.uid = uid
        self.archive_path = archive_path
        self.dest = dest
        self.params = params
        self.state = STATE_PENDING
        self.error_code: Optional[str] = None
        self.error_msg: Optional[str] = None
        self.warnings: List[str] = []
        self.blocked = 0
        self.created_at = time.time()
        self.updated_at = self.created_at
        self.total_bytes = 0
        self.done_bytes = 0
        self.total_files = 0
        self.done_files = 0
        self.current_entry: Optional[str] = None
        self.cancel_event = threading.Event()
        self.context: Optional[ExtractionContext] = None

    @property
    def progress(self) -> float:
        if self.state in (STATE_DONE,):
            return 1.0
        if self.total_bytes > 0:
            return min(1.0, self.done_bytes / self.total_bytes)
        if self.total_files > 0:
            return min(1.0, self.done_files / self.total_files)
        return 0.0

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "uid": self.uid,
            "archive_path": self.archive_path,
            "archive_name": os.path.basename(self.archive_path),
            "dest": self.dest,
            "state": self.state,
            "progress": round(self.progress, 4),
            "total_bytes": self.total_bytes,
            "done_bytes": self.done_bytes,
            "total_files": self.total_files,
            "done_files": self.done_files,
            "current_entry": self.current_entry,
            "error": (
                {"code": self.error_code, "message": self.error_msg}
                if self.error_code
                else None
            ),
            "warnings": self.warnings,
            "blocked": self.blocked,
            "conflict": self.params.get("conflict"),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "finished": self.state in TERMINAL_STATES,
        }


class TaskManager:
    """线程池 + 队列，负责任务的排队、执行、取消与持久化。"""

    def __init__(self, app) -> None:
        self.app = app
        self.queue: "queue.Queue[Optional[Task]]" = queue.Queue(maxsize=QUEUE_LIMIT)
        self.tasks: Dict[str, Task] = {}
        self._lock = threading.RLock()
        self._workers: List[threading.Thread] = []
        self._stopping = threading.Event()

    # -- 生命周期 -----------------------------------------------------------

    def startup(self) -> None:
        self._mark_orphans_interrupted()
        count = _worker_count()
        for index in range(count):
            thread = threading.Thread(
                target=self._worker_loop, name="unbox-worker-%d" % index, daemon=True
            )
            thread.start()
            self._workers.append(thread)
        log.info("任务队列就绪，worker 数 %d", count)

    def shutdown(self, timeout: float = 8.0) -> None:
        """在超时预算内收敛：取消运行中任务，落库，然后返回。"""
        self._stopping.set()
        deadline = time.monotonic() + timeout

        with self._lock:
            running = [t for t in self.tasks.values() if t.state in (STATE_RUNNING, STATE_PENDING)]
        for task in running:
            task.cancel_event.set()

        # 叫醒阻塞在队列上的 worker
        for _ in self._workers:
            try:
                self.queue.put_nowait(None)
            except queue.Full:
                break

        for thread in self._workers:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            thread.join(timeout=remaining)

        # 到点还没停下来的，如实标记为「已中断」并落库——绝不在这里死等，
        # 否则应用中心会判定停止失败
        with self._lock:
            for task in self.tasks.values():
                if task.state in (STATE_RUNNING, STATE_PENDING):
                    task.state = STATE_INTERRUPTED
                    task.error_code = "interrupted"
                    task.error_msg = "服务停止，任务已中断"
                    task.updated_at = time.time()
                    self._persist(task)
        log.info("任务队列已停止")

    def _mark_orphans_interrupted(self) -> None:
        """把上次进程遗留的 running/pending 任务改写成「已中断」。"""
        try:
            with self.app.cache.lock:
                cursor = self.app.cache.conn.execute(
                    "UPDATE tasks SET state = ?, error_code = ?, error_msg = ?, updated_at = ?"
                    " WHERE state IN (?, ?)",
                    (STATE_INTERRUPTED, "interrupted", "服务重启，任务已中断", time.time(),
                     STATE_RUNNING, STATE_PENDING),
                )
                self.app.cache.conn.commit()
            if cursor.rowcount:
                log.info("已把 %d 个遗留任务标记为「已中断」", cursor.rowcount)
        except Exception as exc:  # noqa: BLE001 - 启动期不因清理失败而起不来
            log.warning("清理遗留任务失败：%s", exc)

    # -- 提交 ---------------------------------------------------------------

    def submit(
        self,
        user: GatewayUser,
        archive_path: str,
        dest: str,
        entries: Optional[Sequence[str]] = None,
        conflict: str = CONFLICT_SKIP,
        encoding: Optional[str] = None,
        password_token: Optional[str] = None,
    ) -> Task:
        """校验参数并把任务排入队列。"""
        if self._stopping.is_set():
            raise AppError("服务正在停止，暂时无法提交新任务", code="shutting_down", status=503)
        if conflict not in CONFLICT_POLICIES:
            raise BadRequest("未知的冲突处理方式：%s" % conflict)

        real_archive = archive.resolve_archive(user, archive_path)
        from . import access

        real_dest = access.resolve_write_dir(user, dest)
        if real_dest == os.path.dirname(real_archive) and not entries:
            log.info("解压目标与压缩包同目录：%s", real_dest)

        task = Task(
            uid=user.uid,
            archive_path=real_archive,
            dest=real_dest,
            params={
                "entries": list(entries) if entries else None,
                "conflict": conflict,
                "encoding": encoding,
                "password_token": password_token,
            },
        )
        with self._lock:
            self.tasks[task.id] = task
            self._persist(task)
        try:
            self.queue.put_nowait(task)
        except queue.Full:
            task.state = STATE_FAILED
            task.error_code = "queue_full"
            task.error_msg = "排队任务过多，请稍后再试"
            self._persist(task)
            raise AppError(task.error_msg, code="queue_full", status=503) from None

        log.info("任务 %s 已排队：%s -> %s", task.id, os.path.basename(real_archive), real_dest)
        return task

    # -- 查询 ---------------------------------------------------------------

    def get(self, user: GatewayUser, task_id: str) -> Task:
        with self._lock:
            task = self.tasks.get(task_id)
        if task is None:
            record = self._load(task_id)
            if record is None:
                raise NotFound("任务不存在：%s" % task_id)
            if record["uid"] != user.uid and not user.is_admin:
                raise Forbidden("无权查看该任务")
            return self._task_from_row(record)
        if task.uid != user.uid and not user.is_admin:
            raise Forbidden("无权查看该任务")
        return task

    def list_for(self, user: GatewayUser, limit: int = 50) -> List[dict]:
        """列出该用户的任务：内存中的活跃任务优先，其余从库里补。"""
        with self._lock:
            live = {t.id: t.to_dict() for t in self.tasks.values() if t.uid == user.uid}

        rows = []
        with self.app.cache.lock:
            cursor = self.app.cache.conn.execute(
                "SELECT * FROM tasks WHERE uid = ? ORDER BY created_at DESC LIMIT ?",
                (user.uid, limit),
            )
            rows = cursor.fetchall()

        merged: List[dict] = []
        seen = set()
        for row in rows:
            item = live.get(row["id"]) or self._row_to_dict(row)
            merged.append(item)
            seen.add(row["id"])
        for task_id, item in live.items():
            if task_id not in seen:
                merged.append(item)

        merged.sort(key=lambda item: item["created_at"], reverse=True)
        return merged[:limit]

    def cancel(self, user: GatewayUser, task_id: str) -> Task:
        task = self.get(user, task_id)
        if task.state in TERMINAL_STATES:
            return task
        task.cancel_event.set()
        if task.state == STATE_PENDING:
            # 还没被 worker 领走，直接置终态；worker 领到时会跳过
            task.state = STATE_CANCELED
            task.updated_at = time.time()
            self._persist(task)
        log.info("任务 %s 收到取消请求", task_id)
        return task

    def clear_history(self, user: GatewayUser) -> int:
        """清空该用户的已结束任务记录。"""
        with self._lock:
            removed = [
                task_id
                for task_id, task in self.tasks.items()
                if task.uid == user.uid and task.state in TERMINAL_STATES
            ]
            for task_id in removed:
                self.tasks.pop(task_id, None)
        with self.app.cache.lock:
            cursor = self.app.cache.conn.execute(
                "DELETE FROM tasks WHERE uid = ? AND state NOT IN (?, ?)",
                (user.uid, STATE_RUNNING, STATE_PENDING),
            )
            self.app.cache.conn.commit()
        return cursor.rowcount

    # -- 执行 ---------------------------------------------------------------

    def _worker_loop(self) -> None:
        while not self._stopping.is_set():
            try:
                task = self.queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if task is None:
                self.queue.task_done()
                break
            try:
                self._run_task(task)
            except Exception:  # noqa: BLE001 - worker 绝不能因单个任务崩掉
                log.exception("任务 %s 执行时发生未捕获异常", task.id)
            finally:
                self.queue.task_done()

    def _run_task(self, task: Task) -> None:
        if task.cancel_event.is_set():
            self._finish(task, STATE_CANCELED)
            return

        task.state = STATE_RUNNING
        task.updated_at = time.time()
        self._persist(task)

        user = GatewayUser(task.uid, task.uid, False, _safe_int(task.uid))
        engine = None
        ctx: Optional[ExtractionContext] = None
        try:
            engine, _ = archive.open_engine(
                self.app,
                user,
                task.archive_path,
                encoding=task.params.get("encoding"),
                password_token=task.params.get("password_token"),
            )
            selected = engine.select(task.params.get("entries"))

            ctx = ExtractionContext(
                dest=task.dest,
                archive_size=engine.archive_size,
                conflict=task.params.get("conflict") or CONFLICT_SKIP,
                cancel_event=task.cancel_event,
                on_progress=lambda c: self._on_progress(task, c),
            )
            task.context = ctx

            result = engine.extract(selected, ctx)
            task.warnings = result.warnings
            task.blocked = result.blocked
            self._sync_from_context(task, ctx)
            self._finish(task, STATE_DONE)
            log.info(
                "任务 %s 完成：解出 %d 个文件 / %s，拦截 %d",
                task.id, result.extracted_files, security.human_size(result.extracted_bytes),
                result.blocked,
            )
        except Canceled:
            if ctx is not None:
                ctx.rollback()
            self._finish(task, STATE_CANCELED, "canceled", "任务已取消，已写出的文件已清理")
        except security.SecurityError as exc:
            if ctx is not None:
                ctx.rollback()
            state = STATE_BOMB if exc.code == "bomb_suspected" else STATE_FAILED
            self._finish(task, state, exc.code, exc.message)
        except AppError as exc:
            if ctx is not None:
                ctx.rollback()
            self._finish(task, STATE_FAILED, exc.code, exc.message)
        except OSError as exc:
            if ctx is not None:
                ctx.rollback()
            self._finish(task, STATE_FAILED, "io_error", "写入失败：%s" % exc.strerror or str(exc))
        except Exception as exc:  # noqa: BLE001
            log.exception("任务 %s 失败", task.id)
            if ctx is not None:
                ctx.rollback()
            self._finish(task, STATE_FAILED, "internal_error", "解压过程中发生错误：%s" % exc)
        finally:
            task.context = None
            if engine is not None:
                engine.close()

    def _on_progress(self, task: Task, ctx: ExtractionContext) -> None:
        self._sync_from_context(task, ctx)
        self._persist(task)

    @staticmethod
    def _sync_from_context(task: Task, ctx: ExtractionContext) -> None:
        task.total_bytes = ctx.total_bytes
        task.done_bytes = ctx.done_bytes
        task.total_files = ctx.total_files
        task.done_files = ctx.done_files
        task.current_entry = ctx.current_entry
        task.warnings = list(ctx.warnings)
        task.blocked = ctx.blocked
        task.updated_at = time.time()

    def _finish(
        self,
        task: Task,
        state: str,
        error_code: Optional[str] = None,
        error_msg: Optional[str] = None,
    ) -> None:
        task.state = state
        task.error_code = error_code
        task.error_msg = error_msg
        task.updated_at = time.time()
        self._persist(task)
        self._trim_history(task.uid)

    # -- 持久化 -------------------------------------------------------------

    def _persist(self, task: Task) -> None:
        """把任务写进 SQLite。**params 里的 password_token 不落库**。"""
        params = dict(task.params)
        params.pop("password_token", None)
        try:
            with self.app.cache.lock:
                self.app.cache.conn.execute(
                    "INSERT OR REPLACE INTO tasks(id, uid, archive_path, dest, params, state,"
                    " progress, total_bytes, done_bytes, total_files, done_files,"
                    " error_code, error_msg, warnings, created_at, updated_at)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        task.id, task.uid, task.archive_path, task.dest,
                        json.dumps(params, ensure_ascii=False), task.state, task.progress,
                        task.total_bytes, task.done_bytes, task.total_files, task.done_files,
                        task.error_code, task.error_msg,
                        json.dumps(task.warnings[:50], ensure_ascii=False),
                        task.created_at, task.updated_at,
                    ),
                )
                self.app.cache.conn.commit()
        except Exception as exc:  # noqa: BLE001 - 落库失败不应中断解压
            log.warning("任务 %s 落库失败：%s", task.id, exc)

    def _load(self, task_id: str):
        with self.app.cache.lock:
            return self.app.cache.conn.execute(
                "SELECT * FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()

    def _trim_history(self, uid: str) -> None:
        try:
            with self.app.cache.lock:
                self.app.cache.conn.execute(
                    "DELETE FROM tasks WHERE uid = ? AND id NOT IN ("
                    " SELECT id FROM tasks WHERE uid = ? ORDER BY created_at DESC LIMIT ?)",
                    (uid, uid, HISTORY_LIMIT),
                )
                self.app.cache.conn.commit()
        except Exception as exc:  # noqa: BLE001
            log.debug("清理历史任务失败：%s", exc)

    @staticmethod
    def _row_to_dict(row) -> dict:
        params = json.loads(row["params"] or "{}")
        total = row["total_bytes"] or 0
        return {
            "id": row["id"],
            "uid": row["uid"],
            "archive_path": row["archive_path"],
            "archive_name": os.path.basename(row["archive_path"]),
            "dest": row["dest"],
            "state": row["state"],
            "progress": round(row["progress"] or 0.0, 4),
            "total_bytes": total,
            "done_bytes": row["done_bytes"] or 0,
            "total_files": row["total_files"] or 0,
            "done_files": row["done_files"] or 0,
            "current_entry": None,
            "error": (
                {"code": row["error_code"], "message": row["error_msg"]}
                if row["error_code"]
                else None
            ),
            "warnings": json.loads(row["warnings"] or "[]"),
            "blocked": 0,
            "conflict": params.get("conflict"),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "finished": row["state"] in TERMINAL_STATES,
        }

    def _task_from_row(self, row) -> Task:
        params = json.loads(row["params"] or "{}")
        task = Task(row["uid"], row["archive_path"], row["dest"], params)
        task.id = row["id"]
        task.state = row["state"]
        task.total_bytes = row["total_bytes"] or 0
        task.done_bytes = row["done_bytes"] or 0
        task.total_files = row["total_files"] or 0
        task.done_files = row["done_files"] or 0
        task.error_code = row["error_code"]
        task.error_msg = row["error_msg"]
        task.warnings = json.loads(row["warnings"] or "[]")
        task.created_at = row["created_at"]
        task.updated_at = row["updated_at"]
        return task


def _safe_int(value: str) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
