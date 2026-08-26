"""security.py 的安全校验用例：路径穿越、链接、炸弹、授权根。"""

import os
import shutil
import tempfile
import unittest

import _bootstrap  # noqa: F401

from unbox import security
from unbox.errors import Forbidden, SecurityError


class SanitizeEntryNameTest(unittest.TestCase):
    def test_normal_names_pass(self):
        cases = {
            "a.txt": "a.txt",
            "dir/a.txt": "dir/a.txt",
            "./dir/a.txt": "dir/a.txt",
            "dir//a.txt": "dir/a.txt",
            "/leading/abs.txt": "leading/abs.txt",
            "中文 目录/文件 (1).txt": "中文 目录/文件 (1).txt",
            "dir\\win.txt": "dir/win.txt",
        }
        for raw, expected in cases.items():
            self.assertEqual(security.sanitize_entry_name(raw), expected, raw)

    def test_traversal_rejected(self):
        bad = [
            "../etc/passwd",
            "a/../../etc/passwd",
            "..\\..\\windows\\system32",
            "a/b/..",
            "....//....//etc",  # 仅当归一化后确实出现 '..' 段才拒绝
        ]
        for raw in bad[:4]:
            with self.assertRaises(SecurityError, msg=raw):
                security.sanitize_entry_name(raw)

    def test_drive_letter_and_unc_rejected(self):
        for raw in ("C:/windows", "c:file", "//server/share/x"):
            with self.assertRaises(SecurityError, msg=raw):
                security.sanitize_entry_name(raw)

    def test_empty_and_nul_rejected(self):
        for raw in ("", "   ", "a\x00b", "./", "."):
            with self.assertRaises(SecurityError, msg=repr(raw)):
                security.sanitize_entry_name(raw)

    def test_control_characters_rejected(self):
        with self.assertRaises(SecurityError):
            security.sanitize_entry_name("evil\x1b[31mname")

    def test_overlong_rejected(self):
        with self.assertRaises(SecurityError):
            security.sanitize_entry_name("a" * (security.MAX_ENTRY_NAME_LEN + 1))
        with self.assertRaises(SecurityError):
            security.sanitize_entry_name("x" * 300 + "/a")


class ValidateDestTest(unittest.TestCase):
    def setUp(self):
        self.root = os.path.realpath(tempfile.mkdtemp(prefix="unbox-test-"))
        self.dest = os.path.join(self.root, "dest")
        os.makedirs(self.dest)
        self.addCleanup(shutil.rmtree, self.root, True)

    def test_inside_dest(self):
        got = security.validate_dest("sub/a.txt", self.dest)
        self.assertEqual(got, os.path.join(self.dest, "sub", "a.txt"))

    def test_traversal_blocked(self):
        with self.assertRaises(SecurityError):
            security.validate_dest("../outside.txt", self.dest)

    def test_symlink_escape_blocked(self):
        """目标目录内已存在指向外部的软链时，穿过它的写入必须被拒绝。"""
        outside = os.path.join(self.root, "outside")
        os.makedirs(outside)
        os.symlink(outside, os.path.join(self.dest, "link"))
        with self.assertRaises(SecurityError):
            security.validate_dest("link/evil.txt", self.dest)

    def test_dest_itself_is_symlink_ok(self):
        """目标目录本身是软链是合法的（NAS 上很常见），不应误杀。"""
        real_dest = os.path.join(self.root, "realdest")
        os.makedirs(real_dest)
        linked = os.path.join(self.root, "linkdest")
        os.symlink(real_dest, linked)
        got = security.validate_dest("a.txt", linked)
        self.assertEqual(got, os.path.join(real_dest, "a.txt"))


class SpecialEntryTest(unittest.TestCase):
    def test_classify(self):
        import stat as _stat

        self.assertIsNone(security.classify_special("a", _stat.S_IFREG | 0o644))
        self.assertIsNone(security.classify_special("d", _stat.S_IFDIR | 0o755))
        self.assertIn("符号链接", security.classify_special("l", _stat.S_IFLNK | 0o777))
        self.assertIn("设备", security.classify_special("c", _stat.S_IFCHR | 0o666))
        self.assertIn("管道", security.classify_special("p", _stat.S_IFIFO | 0o666))

    def test_safe_file_mode_strips_setuid(self):
        self.assertEqual(security.safe_file_mode(0o4755), 0o755)
        self.assertEqual(security.safe_file_mode(0o2755), 0o755)
        self.assertEqual(security.safe_file_mode(0o000), 0o600)


class BombGuardTest(unittest.TestCase):
    """阈值一律显式传入：默认值可被环境变量覆盖，测试不应依赖运行环境。"""

    GIB = 1024 * 1024 * 1024

    def guard(self, archive_size, ratio=200, min_written=None):
        return security.BombGuard(
            archive_size=archive_size, ratio=ratio, min_written=min_written or self.GIB
        )

    def test_small_archive_high_ratio_not_triggered_below_floor(self):
        guard = self.guard(archive_size=1024)
        guard.add(500 * 1024 * 1024)  # 高倍率但未超过 1GiB 绝对量
        guard.check()  # 不应抛出

    def test_bomb_detected(self):
        guard = self.guard(archive_size=1024 * 1024)  # 1MiB 包
        with self.assertRaises(SecurityError) as ctx:
            for _ in range(40):
                guard.add(64 * 1024 * 1024)  # 累计 2.5GiB，倍率 2560
        self.assertEqual(ctx.exception.code, "bomb_suspected")

    def test_normal_ratio_ok(self):
        guard = self.guard(archive_size=2 * self.GIB)
        for _ in range(40):
            guard.add(64 * 1024 * 1024)  # 2.5GiB / 2GiB，倍率约 1.25

    def test_check_interval_never_exceeds_floor(self):
        """采样间隔必须 <= 判定下限，否则阈值调低后第一个采样点永远到不了。"""
        guard = security.BombGuard(archive_size=1024, ratio=50, min_written=4 * 1024 * 1024)
        self.assertLessEqual(guard.check_interval, 4 * 1024 * 1024)
        with self.assertRaises(SecurityError):
            for _ in range(10):
                guard.add(1024 * 1024)


class FreeSpaceTest(unittest.TestCase):
    def test_absurd_requirement_rejected(self):
        with self.assertRaises(SecurityError) as ctx:
            security.check_free_space(tempfile.gettempdir(), 1 << 60)
        self.assertEqual(ctx.exception.code, "no_space")

    def test_zero_is_noop(self):
        security.check_free_space(tempfile.gettempdir(), 0)


class ReadPathTest(unittest.TestCase):
    def setUp(self):
        self.root = os.path.realpath(tempfile.mkdtemp(prefix="unbox-test-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.allowed = os.path.join(self.root, "allowed")
        os.makedirs(os.path.join(self.allowed, "sub"))
        self.roots = security.normalize_roots([self.allowed])

    def test_allowed(self):
        target = os.path.join(self.allowed, "sub", "a.zip")
        self.assertEqual(security.validate_read_path(target, self.roots), target)

    def test_outside_rejected(self):
        with self.assertRaises(Forbidden):
            security.validate_read_path(os.path.join(self.root, "other.zip"), self.roots)

    def test_traversal_rejected(self):
        with self.assertRaises(Forbidden):
            security.validate_read_path(self.allowed + "/../other.zip", self.roots)

    def test_symlink_escape_rejected(self):
        outside = os.path.join(self.root, "outside")
        os.makedirs(outside)
        link = os.path.join(self.allowed, "esc")
        os.symlink(outside, link)
        with self.assertRaises(Forbidden):
            security.validate_read_path(os.path.join(link, "a.zip"), self.roots)

    def test_no_roots_rejected(self):
        with self.assertRaises(Forbidden) as ctx:
            security.validate_read_path("/vol1/x.zip", [])
        self.assertEqual(ctx.exception.code, "no_authorized_path")

    def test_relative_rejected(self):
        with self.assertRaises(Forbidden):
            security.validate_read_path("relative/x.zip", self.roots)


class NestDepthTest(unittest.TestCase):
    def test_limit(self):
        security.check_nest_depth(security.MAX_NEST_DEPTH)
        with self.assertRaises(SecurityError):
            security.check_nest_depth(security.MAX_NEST_DEPTH + 1)


if __name__ == "__main__":
    unittest.main()
