"""7zz 引擎：列目录、加密、分卷、流式读取、暂存搬移解压。

7zz 不可用时整个模块跳过——目标机上一定有（随包分发），但开发机上不一定。
样本用 7zz 自己现造，不提交任何二进制。
"""

import os
import shutil
import subprocess
import tempfile
import unittest

import _bootstrap  # noqa: F401

from unbox import capabilities, log
from unbox.engines.base import ExtractionContext
from unbox.engines.sevenzip_engine import (
    SevenZipEngine, _mode_from_string, _parse_attributes, _parse_mtime,
)
from unbox.errors import PasswordRequired, PasswordWrong

log.setup("CRITICAL")
CAPS = capabilities.get()
HAS_7Z = CAPS.seven_zip.available


class ParsingTest(unittest.TestCase):
    """纯解析函数不依赖 7zz 是否存在。"""

    def test_attributes(self):
        self.assertEqual(_parse_attributes("A lrwxrwxrwx"), ("symlink", 0o777))
        self.assertEqual(_parse_attributes("D drwxr-xr-x"), ("dir", 0o755))
        self.assertEqual(_parse_attributes("A_ -rw-r--r--"), ("file", 0o644))
        self.assertEqual(_parse_attributes("A"), ("file", 0))
        self.assertEqual(_parse_attributes(""), ("file", 0))

    def test_mode_from_string(self):
        self.assertEqual(_mode_from_string("rwxr-xr-x"), 0o755)
        self.assertEqual(_mode_from_string("rw-r--r--"), 0o644)
        self.assertEqual(_mode_from_string("---------"), 0)
        self.assertEqual(_mode_from_string("short"), 0)

    def test_mtime(self):
        self.assertIsNotNone(_parse_mtime("2026-08-26 09:11:27.6695960"))
        self.assertIsNone(_parse_mtime(""))
        self.assertIsNone(_parse_mtime("不是时间"))


@unittest.skipUnless(HAS_7Z, "本机没有可用的 7zz")
class SevenZipEngineTest(unittest.TestCase):
    ZZ = CAPS.seven_zip.path

    @classmethod
    def setUpClass(cls):
        cls.root = tempfile.mkdtemp(prefix="unbox-7z-")
        src = os.path.join(cls.root, "src", "sub")
        os.makedirs(src)
        with open(os.path.join(cls.root, "src", "a.txt"), "w", encoding="utf-8") as fh:
            fh.write("hello world\n")
        with open(os.path.join(cls.root, "src", "中文.txt"), "w", encoding="utf-8") as fh:
            fh.write("中文内容\n")
        with open(os.path.join(src, "data.bin"), "wb") as fh:
            fh.write(os.urandom(64 * 1024))

        cls._make("plain.7z", [])
        cls._make("enc.7z", ["-pSECRET"])
        cls._make("hdrenc.7z", ["-pSECRET", "-mhe=on"])
        cls._make("aes.zip", ["-tzip", "-pSECRET", "-mem=AES256"])
        subprocess.run(
            [cls.ZZ, "a", "-bso0", "-bse0", "-v32k",
             os.path.join(cls.root, "vol.7z"), os.path.join(src, "data.bin")],
            check=True,
        )

    @classmethod
    def _make(cls, name, extra):
        subprocess.run(
            [cls.ZZ, "a", "-bso0", "-bse0", *extra, os.path.join(cls.root, name),
             os.path.join(cls.root, "src", "a.txt"),
             os.path.join(cls.root, "src", "中文.txt"),
             os.path.join(cls.root, "src", "sub")],
            check=True,
        )

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root, ignore_errors=True)

    def setUp(self):
        self.dest = tempfile.mkdtemp(prefix="unbox-7z-dest-")
        self.addCleanup(shutil.rmtree, self.dest, True)

    def archive(self, name):
        return os.path.join(self.root, name)

    def dest_files(self):
        found = []
        for root, _, files in os.walk(self.dest):
            for name in files:
                found.append(os.path.relpath(os.path.join(root, name), self.dest))
        return sorted(found)

    # -- 列目录 -----------------------------------------------------------

    def test_list_and_info(self):
        with SevenZipEngine(self.archive("plain.7z"), CAPS, "7z") as engine:
            names = sorted(e.name for e in engine.list_entries())
            self.assertEqual(names, ["a.txt", "sub", "sub/data.bin", "中文.txt"])
            info = engine.info()
            self.assertTrue(info.solid)
            self.assertFalse(info.encrypted)
            self.assertEqual(info.engine, "7zz")

    def test_directory_and_mode_parsed(self):
        with SevenZipEngine(self.archive("plain.7z"), CAPS, "7z") as engine:
            by_name = {e.name: e for e in engine.list_entries()}
            self.assertTrue(by_name["sub"].is_dir)
            self.assertEqual(by_name["a.txt"].mode, 0o644)
            self.assertEqual(by_name["a.txt"].size, 12)

    def test_stream_single_entry(self):
        with SevenZipEngine(self.archive("plain.7z"), CAPS, "7z") as engine:
            with engine.open_entry(engine.find_entry("中文.txt")) as stream:
                self.assertEqual(stream.read().decode("utf-8"), "中文内容\n")

    def test_partial_read_is_not_an_error(self):
        """只读几个字节就关流时，7zz 会收到 SIGPIPE 而非零退出，这不是错误。"""
        with SevenZipEngine(self.archive("plain.7z"), CAPS, "7z") as engine:
            with engine.open_entry(engine.find_entry("sub/data.bin")) as stream:
                self.assertEqual(len(stream.read(16)), 16)

    # -- 加密 -------------------------------------------------------------

    def test_encrypted_entries_marked(self):
        with SevenZipEngine(self.archive("enc.7z"), CAPS, "7z") as engine:
            self.assertTrue(engine.info().encrypted)

    def test_read_encrypted_without_password_fails(self):
        with SevenZipEngine(self.archive("enc.7z"), CAPS, "7z") as engine:
            with self.assertRaises((PasswordWrong, PasswordRequired)):
                with engine.open_entry(engine.find_entry("a.txt")) as stream:
                    stream.read()

    def test_read_encrypted_with_password(self):
        with SevenZipEngine(self.archive("enc.7z"), CAPS, "7z", password="SECRET") as engine:
            with engine.open_entry(engine.find_entry("a.txt")) as stream:
                self.assertEqual(stream.read().decode(), "hello world\n")

    def test_verify_password(self):
        with SevenZipEngine(self.archive("enc.7z"), CAPS, "7z", password="SECRET") as engine:
            self.assertTrue(engine.verify_password("SECRET"))
            self.assertFalse(engine.verify_password("nope"))

    def test_header_encrypted_requires_password_to_list(self):
        with SevenZipEngine(self.archive("hdrenc.7z"), CAPS, "7z") as engine:
            with self.assertRaises(PasswordRequired):
                engine.list_entries()
        with SevenZipEngine(self.archive("hdrenc.7z"), CAPS, "7z", password="SECRET") as engine:
            self.assertEqual(len(engine.list_entries()), 4)

    def test_aes_zip_via_7zz(self):
        with SevenZipEngine(self.archive("aes.zip"), CAPS, "zip", password="SECRET") as engine:
            with engine.open_entry(engine.find_entry("a.txt")) as stream:
                self.assertEqual(stream.read().decode(), "hello world\n")

    # -- 分卷 -------------------------------------------------------------

    def test_split_volumes(self):
        with SevenZipEngine(self.archive("vol.7z.001"), CAPS, "split") as engine:
            self.assertEqual([e.name for e in engine.list_entries()], ["data.bin"])
            volumes = engine.info().volumes
            self.assertTrue(volumes and volumes[0] == "vol.7z.001")

    # -- 解压 -------------------------------------------------------------

    def test_extract_all(self):
        with SevenZipEngine(self.archive("plain.7z"), CAPS, "7z") as engine:
            ctx = ExtractionContext(self.dest, engine.archive_size)
            result = engine.extract(engine.list_entries(), ctx)
        self.assertEqual(result.extracted_files, 3)
        self.assertEqual(
            self.dest_files(),
            sorted(["a.txt", "中文.txt", os.path.join("sub", "data.bin")]),
        )

    def test_staging_directory_is_cleaned_up(self):
        with SevenZipEngine(self.archive("plain.7z"), CAPS, "7z") as engine:
            ctx = ExtractionContext(self.dest, engine.archive_size)
            engine.extract(engine.list_entries(), ctx)
        leftovers = [d for d in os.listdir(self.dest) if d.startswith(".unbox-staging")]
        self.assertEqual(leftovers, [])

    def test_extract_subset(self):
        with SevenZipEngine(self.archive("plain.7z"), CAPS, "7z") as engine:
            ctx = ExtractionContext(self.dest, engine.archive_size)
            engine.extract(engine.select(["a.txt"]), ctx)
        self.assertEqual(self.dest_files(), ["a.txt"])

    def test_extract_encrypted_with_wrong_password_leaves_nothing(self):
        with SevenZipEngine(self.archive("enc.7z"), CAPS, "7z", password="WRONG") as engine:
            ctx = ExtractionContext(self.dest, engine.archive_size)
            with self.assertRaises((PasswordWrong, PasswordRequired)):
                engine.extract(engine.list_entries(), ctx)
        self.assertEqual(os.listdir(self.dest), [])

    def test_symlink_entries_are_skipped(self):
        link_root = os.path.join(self.root, "lnk")
        os.makedirs(link_root, exist_ok=True)
        with open(os.path.join(link_root, "a.txt"), "w") as fh:
            fh.write("hi")
        link = os.path.join(link_root, "link")
        if not os.path.lexists(link):
            os.symlink("/etc/passwd", link)
        archive_path = os.path.join(self.root, "withlink.7z")
        if not os.path.exists(archive_path):
            subprocess.run(
                [self.ZZ, "a", "-bso0", "-bse0", "-snl", archive_path, "."],
                cwd=link_root, check=True,
            )

        with SevenZipEngine(archive_path, CAPS, "7z") as engine:
            kinds = {e.name: e.kind for e in engine.list_entries()}
            self.assertEqual(kinds.get("link"), "symlink")
            ctx = ExtractionContext(self.dest, engine.archive_size)
            result = engine.extract(engine.list_entries(), ctx)
        self.assertGreaterEqual(result.blocked, 1)
        self.assertEqual(self.dest_files(), ["a.txt"])
        self.assertFalse(
            any(os.path.islink(os.path.join(self.dest, f)) for f in os.listdir(self.dest))
        )


if __name__ == "__main__":
    unittest.main()
