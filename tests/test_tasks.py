"""任务系统：提交、进度、取消、按用户隔离、重启后中断标记。"""

import os
import shutil
import tempfile
import time
import unittest

import _bootstrap  # noqa: F401
import fixtures

from unbox import log
from unbox.auth import GatewayUser
from unbox.errors import Forbidden, NotFound

log.setup("CRITICAL")


def _fresh_app(root: str):
    """在隔离目录里构造一个 Application（每个用例一套独立数据库）。"""
    import importlib

    os.environ["UNBOX_DEV_ROOTS"] = root
    # 模拟平台注入的授权目录：用例里的用户是带数值 uid 的「真实」用户，
    # 走的是授权路径而不是开发模式回退，才能真正测到授权边界。
    os.environ["TRIM_DATA_ACCESSIBLE_PATHS"] = root
    os.environ["TRIM_PKGVAR"] = os.path.join(root, "var")
    os.environ["TRIM_PKGTMP"] = os.path.join(root, "tmp")
    for name in ("unbox.paths", "unbox.access", "unbox.cache", "unbox.tasks", "unbox.app"):
        importlib.reload(importlib.import_module(name))
    from unbox.app import Application

    app = Application()
    app.startup()
    return app


class TaskManagerTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="unbox-task-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.dest = os.path.join(self.dir, "dest")
        os.makedirs(self.dest)
        self.archive = fixtures.normal_zip(os.path.join(self.dir, "n.zip"))
        self.app = _fresh_app(self.dir)
        self.addCleanup(self.app.shutdown, 3.0)
        self.user = GatewayUser("1000", "alice", False, 1000)
        self.other = GatewayUser("1001", "bob", False, 1001)

    def wait_for(self, task_id, timeout=10.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            task = self.app.tasks.get(self.user, task_id)
            if task.state in ("done", "failed", "canceled", "bomb_suspected", "interrupted"):
                return task
            time.sleep(0.05)
        self.fail("任务未在 %.1f 秒内结束" % timeout)

    def test_extract_whole_archive(self):
        task = self.app.tasks.submit(self.user, self.archive, self.dest)
        finished = self.wait_for(task.id)
        self.assertEqual(finished.state, "done")
        self.assertEqual(finished.done_files, 3)
        self.assertEqual(finished.progress, 1.0)
        self.assertTrue(os.path.exists(os.path.join(self.dest, "proj", "README.md")))

    def test_extract_selected_entries_only(self):
        task = self.app.tasks.submit(self.user, self.archive, self.dest, entries=["proj/src"])
        self.wait_for(task.id)
        self.assertTrue(os.path.exists(os.path.join(self.dest, "proj", "src", "main.c")))
        self.assertFalse(os.path.exists(os.path.join(self.dest, "proj", "README.md")))

    def test_traversal_entries_are_reported_as_blocked(self):
        evil = fixtures.traversal_zip(os.path.join(self.dir, "e.zip"))
        task = self.app.tasks.submit(self.user, evil, self.dest)
        finished = self.wait_for(task.id)
        self.assertEqual(finished.state, "done")
        self.assertEqual(finished.blocked, 3)
        self.assertTrue(finished.warnings)
        self.assertEqual([f for f in os.listdir(self.dir) if f.startswith("escaped")], [])

    def test_tasks_are_isolated_per_user(self):
        task = self.app.tasks.submit(self.user, self.archive, self.dest)
        self.wait_for(task.id)
        self.assertEqual(len(self.app.tasks.list_for(self.other)), 0)
        with self.assertRaises(Forbidden):
            self.app.tasks.get(self.other, task.id)

    def test_unknown_task_id(self):
        with self.assertRaises(NotFound):
            self.app.tasks.get(self.user, "deadbeef")

    def test_cancel_pending_task(self):
        task = self.app.tasks.submit(self.user, self.archive, self.dest)
        task.cancel_event.set()
        finished = self.wait_for(task.id)
        self.assertIn(finished.state, ("canceled", "done"))

    def test_password_token_is_never_persisted(self):
        task = self.app.tasks.submit(
            self.user, self.archive, self.dest, password_token="super-secret-token"
        )
        self.wait_for(task.id)
        with self.app.cache.lock:
            row = self.app.cache.conn.execute(
                "SELECT params FROM tasks WHERE id = ?", (task.id,)
            ).fetchone()
        self.assertNotIn("super-secret-token", row["params"])

    def test_history_is_cleared(self):
        task = self.app.tasks.submit(self.user, self.archive, self.dest)
        self.wait_for(task.id)
        self.assertGreater(len(self.app.tasks.list_for(self.user)), 0)
        self.app.tasks.clear_history(self.user)
        self.assertEqual(len(self.app.tasks.list_for(self.user)), 0)

    def test_invalid_conflict_policy(self):
        from unbox.errors import BadRequest

        with self.assertRaises(BadRequest):
            self.app.tasks.submit(self.user, self.archive, self.dest, conflict="nuke")

    def test_dest_outside_authorized_roots_is_rejected(self):
        with self.assertRaises(Forbidden):
            self.app.tasks.submit(self.user, self.archive, "/etc")


class RestartTest(unittest.TestCase):
    def test_orphan_running_tasks_become_interrupted(self):
        root = tempfile.mkdtemp(prefix="unbox-orphan-")
        self.addCleanup(shutil.rmtree, root, True)
        app = _fresh_app(root)
        try:
            with app.cache.lock:
                app.cache.conn.execute(
                    "INSERT INTO tasks(id, uid, archive_path, dest, params, state,"
                    " created_at, updated_at) VALUES('orphan','1000','/a.zip','/d','{}',"
                    " 'running', 1, 1)"
                )
                app.cache.conn.commit()
        finally:
            app.shutdown(2.0)

        app2 = _fresh_app(root)
        try:
            with app2.cache.lock:
                row = app2.cache.conn.execute(
                    "SELECT state, error_code FROM tasks WHERE id='orphan'"
                ).fetchone()
            self.assertEqual(row["state"], "interrupted")
            self.assertEqual(row["error_code"], "interrupted")
        finally:
            app2.shutdown(2.0)


if __name__ == "__main__":
    unittest.main()
