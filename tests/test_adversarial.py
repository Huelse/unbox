"""对抗性用例：构造恶意压缩包，确认没有任何字节落到目标目录之外。

这些是「一票否决」级别的检查——任何一条挂了都意味着可以从压缩包写出任意文件。
"""

import os
import shutil
import stat
import tempfile
import unittest

import _bootstrap  # noqa: F401
import fixtures

from unbox import capabilities, log, security
from unbox.engines.base import ExtractionContext
from unbox.engines.tar_engine import TarEngine
from unbox.engines.zip_engine import ZipEngine
from unbox.errors import SecurityError

log.setup("CRITICAL")
CAPS = capabilities.get()


class EscapeAttemptTest(unittest.TestCase):
    """各种路径逃逸写法都必须被拦下，且目标目录外零文件产生。"""

    ATTACKS = [
        b"../escaped.txt",
        b"../../escaped.txt",
        b"a/../../escaped.txt",
        b"a/b/c/../../../../escaped.txt",
        b"..\\escaped.txt",
        b"..\\..\\escaped.txt",
        b"a\\..\\..\\escaped.txt",
        b"./../escaped.txt",
        b".//..//escaped.txt",
        b"C:\\Windows\\escaped.txt",
        b"c:escaped.txt",
        b"//server/share/escaped.txt",
        b"/../escaped.txt",
        b"....//....//escaped.txt",
        b"a/./../../escaped.txt",
    ]

    def setUp(self):
        self.root = os.path.realpath(tempfile.mkdtemp(prefix="unbox-adv-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.dest = os.path.join(self.root, "dest")
        os.makedirs(self.dest)
        # 目标目录外的「诱饵」目录，任何写入都应该失败
        os.makedirs(os.path.join(self.root, "outside"))

    def outside_files(self):
        found = []
        for root, _, files in os.walk(self.root):
            for name in files:
                path = os.path.join(root, name)
                if not path.startswith(self.dest + os.sep) and not path.endswith(".zip") \
                        and not path.endswith(".tar"):
                    found.append(path)
        return found

    def test_every_zip_escape_attempt_is_contained(self):
        archive = os.path.join(self.root, "evil.zip")
        fixtures.write_zip(
            archive,
            [fixtures.ZipEntry(name=name, data=b"pwned") for name in self.ATTACKS]
            + [fixtures.ZipEntry(name=b"legit.txt", data=b"ok")],
        )
        with ZipEngine(archive, CAPS, "zip") as engine:
            ctx = ExtractionContext(self.dest, engine.archive_size)
            result = engine.extract(engine.list_entries(), ctx)

        self.assertEqual(self.outside_files(), [], "有文件写到了目标目录之外")
        self.assertIn("legit.txt", os.listdir(self.dest))
        self.assertGreater(result.blocked, 0)

    def test_each_attack_individually(self):
        """逐条验证，避免某一条被前一条的失败掩盖。"""
        for index, name in enumerate(self.ATTACKS):
            with self.subTest(entry=name):
                dest = os.path.join(self.root, "d%d" % index)
                os.makedirs(dest)
                archive = os.path.join(self.root, "a%d.zip" % index)
                fixtures.write_zip(archive, [fixtures.ZipEntry(name=name, data=b"pwned")])
                with ZipEngine(archive, CAPS, "zip") as engine:
                    ctx = ExtractionContext(dest, engine.archive_size)
                    engine.extract(engine.list_entries(), ctx)
                # 允许被「消毒」后留在 dest 内（例如 /abs.txt -> abs.txt），
                # 但绝不允许出现在 dest 之外
                for produced in os.listdir(self.root):
                    self.assertFalse(
                        produced.startswith("escaped"),
                        "%r 逃逸成功，产生了 %s" % (name, produced),
                    )

    def test_nul_byte_in_name(self):
        with self.assertRaises(SecurityError):
            security.sanitize_entry_name("a\x00/../../etc/passwd")

    def test_very_deep_path_is_allowed_but_contained(self):
        deep = "/".join("d%d" % i for i in range(80)) + "/file.txt"
        resolved = security.validate_dest(deep, self.dest)
        self.assertTrue(resolved.startswith(self.dest + os.sep))

    def test_duplicate_entries_do_not_escape(self):
        archive = os.path.join(self.root, "dup.zip")
        fixtures.write_zip(archive, [
            fixtures.ZipEntry(name=b"same.txt", data=b"first"),
            fixtures.ZipEntry(name=b"same.txt", data=b"second"),
        ])
        with ZipEngine(archive, CAPS, "zip") as engine:
            ctx = ExtractionContext(self.dest, engine.archive_size, conflict="rename")
            engine.extract(engine.list_entries(), ctx)
        self.assertEqual(sorted(os.listdir(self.dest)), ["same (1).txt", "same.txt"])


class SymlinkPlantingTest(unittest.TestCase):
    """经典组合攻击：先放一个指向外部的软链，再往「软链/文件」里写。"""

    def setUp(self):
        self.root = os.path.realpath(tempfile.mkdtemp(prefix="unbox-adv2-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.dest = os.path.join(self.root, "dest")
        os.makedirs(self.dest)
        self.outside = os.path.join(self.root, "outside")
        os.makedirs(self.outside)

    def test_symlink_then_write_through_it(self):
        archive = os.path.join(self.root, "plant.tar")
        import io
        import tarfile

        with tarfile.open(archive, "w") as tar:
            link = tarfile.TarInfo("evil")
            link.type = tarfile.SYMTYPE
            link.linkname = self.outside
            tar.addfile(link)

            payload = b"pwned"
            info = tarfile.TarInfo("evil/planted.txt")
            info.size = len(payload)
            tar.addfile(info, io.BytesIO(payload))

        with TarEngine(archive, CAPS, "tar") as engine:
            ctx = ExtractionContext(self.dest, engine.archive_size)
            engine.extract(engine.list_entries(), ctx)

        # 软链条目被跳过 -> "evil" 成了普通目录 -> 写入落在 dest 内
        self.assertEqual(os.listdir(self.outside), [], "写穿到了目标目录之外")
        self.assertFalse(os.path.islink(os.path.join(self.dest, "evil")))

    def test_hardlink_to_outside_is_skipped(self):
        archive = os.path.join(self.root, "hard.tar")
        import tarfile

        with tarfile.open(archive, "w") as tar:
            hard = tarfile.TarInfo("stolen")
            hard.type = tarfile.LNKTYPE
            hard.linkname = "/etc/shadow"
            tar.addfile(hard)

        with TarEngine(archive, CAPS, "tar") as engine:
            ctx = ExtractionContext(self.dest, engine.archive_size)
            result = engine.extract(engine.list_entries(), ctx)
        self.assertEqual(os.listdir(self.dest), [])
        self.assertEqual(result.blocked, 1)


class PermissionTest(unittest.TestCase):
    def setUp(self):
        self.root = os.path.realpath(tempfile.mkdtemp(prefix="unbox-adv3-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.dest = os.path.join(self.root, "dest")
        os.makedirs(self.dest)

    def test_setuid_and_setgid_are_stripped_from_zip(self):
        archive = os.path.join(self.root, "suid.zip")
        fixtures.write_zip(archive, [
            fixtures.ZipEntry(name=b"suid", data=b"#!/bin/sh\n", mode=0o4755),
            fixtures.ZipEntry(name=b"sgid", data=b"#!/bin/sh\n", mode=0o2755),
        ])
        with ZipEngine(archive, CAPS, "zip") as engine:
            ctx = ExtractionContext(self.dest, engine.archive_size)
            engine.extract(engine.list_entries(), ctx)
        for name in ("suid", "sgid"):
            mode = os.stat(os.path.join(self.dest, name)).st_mode
            self.assertFalse(mode & stat.S_ISUID, name)
            self.assertFalse(mode & stat.S_ISGID, name)


class ConcurrentStagingTest(unittest.TestCase):
    def test_staging_directory_names_are_unique(self):
        """worker ≥ 2 时两个任务解压到同一目录，暂存区不能重名。"""
        from unbox.engines.sevenzip_engine import new_staging_dir

        names = {new_staging_dir("/dest") for _ in range(100)}
        self.assertEqual(len(names), 100)


if __name__ == "__main__":
    unittest.main()
