"""引擎层：列目录、层级切片、解压与安全拦截。"""

import gzip
import os
import shutil
import tempfile
import unittest

import _bootstrap  # noqa: F401
import fixtures

from unbox import capabilities, log, security
from unbox.engines.base import ExtractionContext, build_tree_level, Entry, KIND_DIR
from unbox.engines.tar_engine import SingleFileEngine, TarEngine, _normalize_member_name
from unbox.engines.zip_engine import ZipEngine
from unbox.errors import SecurityError

log.setup("CRITICAL")
CAPS = capabilities.get()


class _Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="unbox-eng-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.dest = os.path.join(self.dir, "dest")
        os.makedirs(self.dest)

    def extract(self, engine, entries=None):
        ctx = ExtractionContext(self.dest, engine.archive_size)
        return engine.extract(entries if entries is not None else engine.list_entries(), ctx)

    def dest_files(self):
        found = []
        for root, _, files in os.walk(self.dest):
            for name in files:
                found.append(os.path.relpath(os.path.join(root, name), self.dest))
        return sorted(found)


class ZipEngineTest(_Base):
    def test_list_and_extract_normal_zip(self):
        path = fixtures.normal_zip(os.path.join(self.dir, "n.zip"))
        with ZipEngine(path, CAPS, "zip") as engine:
            info = engine.info()
            self.assertEqual(info.engine, "zipfile")
            self.assertFalse(info.solid)
            result = self.extract(engine)
        self.assertEqual(result.extracted_files, 3)
        self.assertEqual(result.blocked, 0)
        self.assertEqual(
            self.dest_files(),
            sorted([os.path.join("proj", "README.md"),
                    os.path.join("proj", "中文.txt"),
                    os.path.join("proj", "src", "main.c")]),
        )

    def test_gbk_names_are_not_garbled(self):
        path = fixtures.legacy_encoded_zip(
            os.path.join(self.dir, "g.zip"), fixtures.GBK_NAMES, "gbk"
        )
        with ZipEngine(path, CAPS, "zip") as engine:
            names = [e.name for e in engine.list_entries()]
            self.assertEqual(names, list(fixtures.GBK_NAMES))
            self.assertEqual(engine.info().encoding_detected, "gbk")

    def test_gbk_names_land_on_disk_correctly(self):
        path = fixtures.legacy_encoded_zip(
            os.path.join(self.dir, "g.zip"), fixtures.GBK_NAMES, "gbk"
        )
        with ZipEngine(path, CAPS, "zip") as engine:
            self.extract(engine)
        self.assertIn(os.path.join("工作文档", "年度报告.docx"), self.dest_files())

    def test_forced_encoding_overrides_detection(self):
        path = fixtures.legacy_encoded_zip(
            os.path.join(self.dir, "g.zip"), fixtures.GBK_NAMES, "gbk"
        )
        with ZipEngine(path, CAPS, "zip", encoding="big5") as engine:
            self.assertNotEqual(engine.list_entries()[0].name, fixtures.GBK_NAMES[0])

    def test_traversal_entries_are_blocked_but_rest_extracted(self):
        path = fixtures.traversal_zip(os.path.join(self.dir, "e.zip"))
        with ZipEngine(path, CAPS, "zip") as engine:
            result = self.extract(engine)
        self.assertEqual(result.blocked, 3)
        self.assertIn("safe.txt", self.dest_files())
        # 目标目录之外一个文件都不能出现
        self.assertEqual(
            [f for f in os.listdir(self.dir) if f.startswith("escaped")], []
        )

    def test_symlink_entries_are_skipped(self):
        path = fixtures.symlink_zip(os.path.join(self.dir, "l.zip"))
        with ZipEngine(path, CAPS, "zip") as engine:
            result = self.extract(engine)
        self.assertEqual(result.skipped, 1)
        self.assertEqual(self.dest_files(), ["normal.txt"])
        self.assertFalse(any(os.path.islink(os.path.join(self.dest, f)) for f in os.listdir(self.dest)))

    def test_bomb_is_detected(self):
        path = fixtures.bomb_zip(os.path.join(self.dir, "b.zip"), uncompressed_mb=8)
        with ZipEngine(path, CAPS, "zip") as engine:
            # 把炸弹判定阈值调到测试规模：1KiB 的「压缩包」解出 >1MiB 即判定
            ctx = ExtractionContext(self.dest, archive_size=1024)
            ctx.bomb_guard = security.BombGuard(
                archive_size=1024, ratio=200, min_written=1024 * 1024,
                check_interval=256 * 1024,
            )
            with self.assertRaises(SecurityError) as caught:
                engine.extract(engine.list_entries(), ctx)
        self.assertEqual(caught.exception.code, "bomb_suspected")

    def test_conflict_policies(self):
        path = fixtures.normal_zip(os.path.join(self.dir, "n.zip"))
        with ZipEngine(path, CAPS, "zip") as engine:
            self.extract(engine)
            target = os.path.join(self.dest, "proj", "README.md")
            os.chmod(target, 0o644)
            with open(target, "w", encoding="utf-8") as fh:
                fh.write("local edit")

            ctx = ExtractionContext(self.dest, engine.archive_size, conflict="skip")
            engine.extract(engine.list_entries(), ctx)
            with open(target, encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "local edit")

            ctx = ExtractionContext(self.dest, engine.archive_size, conflict="rename")
            engine.extract(engine.list_entries(), ctx)
            self.assertTrue(os.path.exists(os.path.join(self.dest, "proj", "README (1).md")))

            ctx = ExtractionContext(self.dest, engine.archive_size, conflict="overwrite")
            engine.extract(engine.list_entries(), ctx)
            with open(target, encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "# demo")

    def test_select_by_directory_prefix(self):
        path = fixtures.normal_zip(os.path.join(self.dir, "n.zip"))
        with ZipEngine(path, CAPS, "zip") as engine:
            selected = engine.select(["proj/src"])
            self.assertEqual([e.name for e in selected], ["proj/src/main.c"])

    def test_cancel_rolls_back(self):
        path = fixtures.normal_zip(os.path.join(self.dir, "n.zip"))
        with ZipEngine(path, CAPS, "zip") as engine:
            ctx = ExtractionContext(self.dest, engine.archive_size)
            ctx.cancel_event.set()
            with self.assertRaises(Exception):
                engine.extract(engine.list_entries(), ctx)
            ctx.rollback()
        self.assertEqual(self.dest_files(), [])


class TarEngineTest(_Base):
    def test_normalize_member_name_keeps_traversal_visible(self):
        self.assertEqual(_normalize_member_name("./a/b.txt"), "a/b.txt")
        self.assertEqual(_normalize_member_name("../evil"), "../evil")
        self.assertEqual(_normalize_member_name("./../evil"), "../evil")

    def test_all_compression_variants(self):
        for mode, format_id in (("w", "tar"), ("w:gz", "tar.gz"),
                                ("w:bz2", "tar.bz2"), ("w:xz", "tar.xz")):
            path = fixtures.normal_tar(os.path.join(self.dir, "t." + format_id), mode)
            with TarEngine(path, CAPS, format_id) as engine:
                info = engine.info()
                self.assertEqual(info.entry_count, 4, format_id)
                self.assertEqual(info.solid, format_id != "tar", format_id)

    def test_links_and_devices_are_skipped(self):
        path = fixtures.symlink_tar(os.path.join(self.dir, "l.tar"))
        with TarEngine(path, CAPS, "tar") as engine:
            kinds = {e.name: e.kind for e in engine.list_entries()}
            self.assertEqual(kinds["passwd-link"], "symlink")
            self.assertEqual(kinds["hard-link"], "symlink")   # 硬链接同样按链接处理
            self.assertEqual(kinds["null-device"], "special")
            result = self.extract(engine)
        self.assertEqual(self.dest_files(), ["normal.txt"])
        self.assertEqual(result.blocked, 3)

    def test_traversal_blocked(self):
        path = fixtures.traversal_tar(os.path.join(self.dir, "e.tar"))
        with TarEngine(path, CAPS, "tar") as engine:
            result = self.extract(engine)
        self.assertEqual(result.blocked, 2)
        self.assertIn("safe.txt", self.dest_files())
        self.assertEqual([f for f in os.listdir(self.dir) if f.startswith("escaped")], [])

    def test_setuid_bit_is_stripped(self):
        path = fixtures.setuid_tar(os.path.join(self.dir, "s.tar"))
        with TarEngine(path, CAPS, "tar") as engine:
            self.extract(engine)
        mode = os.stat(os.path.join(self.dest, "evil-suid")).st_mode & 0o7777
        self.assertEqual(mode & 0o4000, 0)
        self.assertEqual(mode & 0o2000, 0)


class SingleFileEngineTest(_Base):
    def test_gzip_single_file(self):
        path = os.path.join(self.dir, "data.txt.gz")
        payload = b"hello world" * 100
        with gzip.open(path, "wb") as fh:
            fh.write(payload)
        with SingleFileEngine(path, CAPS, "gz") as engine:
            entries = engine.list_entries()
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0].name, "data.txt")
            self.assertEqual(entries[0].size, len(payload))
            self.extract(engine)
        with open(os.path.join(self.dest, "data.txt"), "rb") as fh:
            self.assertEqual(fh.read(), payload)


class TreeLevelTest(unittest.TestCase):
    ENTRIES = [
        Entry("proj", KIND_DIR),
        Entry("proj/README.md", size=100, mtime=1000),
        Entry("proj/src/main.c", size=200, mtime=2000),
        Entry("proj/src/lib/util.c", size=300),
        Entry("top.txt", size=5),
    ]

    def test_root_level(self):
        level = build_tree_level(self.ENTRIES, "")
        self.assertEqual([c["name"] for c in level], ["proj", "top.txt"])
        self.assertTrue(level[0]["is_dir"])
        self.assertEqual(level[0]["size"], 600)

    def test_nested_level(self):
        level = build_tree_level(self.ENTRIES, "proj")
        self.assertEqual([c["name"] for c in level], ["src", "README.md"])

    def test_implicit_directories_are_created(self):
        """包里没有显式记录 proj/src/lib/ 目录，也要能点进去。"""
        level = build_tree_level(self.ENTRIES, "proj/src")
        self.assertEqual([c["name"] for c in level], ["lib", "main.c"])

    def test_unknown_level_is_empty(self):
        self.assertEqual(build_tree_level(self.ENTRIES, "nope"), [])


if __name__ == "__main__":
    unittest.main()


class NestedArchiveTest(unittest.TestCase):
    """嵌套压缩包：逐层物化、缓存、深度上限。"""

    def setUp(self):
        import importlib

        self.dir = tempfile.mkdtemp(prefix="unbox-nest-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        os.environ["UNBOX_DEV_ROOTS"] = self.dir
        os.environ["TRIM_DATA_ACCESSIBLE_PATHS"] = self.dir
        os.environ["TRIM_PKGVAR"] = os.path.join(self.dir, "var")
        os.environ["TRIM_PKGTMP"] = os.path.join(self.dir, "tmp")
        for name in ("unbox.paths", "unbox.access", "unbox.archive", "unbox.app"):
            importlib.reload(importlib.import_module(name))
        from unbox.app import Application

        self.app = Application()
        self.app.startup()
        self.addCleanup(self.app.shutdown, 3.0)

        from unbox.auth import GatewayUser

        self.user = GatewayUser("1000", "alice", False, 1000)
        self._build_samples()

    def _build_samples(self):
        inner = fixtures.build_zip([
            fixtures.ZipEntry(name="深处的秘密.txt".encode(), data="第三层".encode(), utf8_flag=True),
        ])
        mid = fixtures.build_zip([
            fixtures.ZipEntry(name=b"inner.zip", data=inner, utf8_flag=True),
            fixtures.ZipEntry(name=b"mid-note.txt", data=b"second", utf8_flag=True),
        ])
        outer = fixtures.build_zip([
            fixtures.ZipEntry(name=b"mid.zip", data=mid, utf8_flag=True),
            fixtures.ZipEntry(name=b"readme.txt", data=b"top", utf8_flag=True),
        ])
        self.outer = os.path.join(self.dir, "outer.zip")
        with open(self.outer, "wb") as fh:
            fh.write(outer)

    def list_level(self, chain):
        from unbox import archive

        return archive.list_level(self.app, self.user, self.outer, chain=chain)

    def test_archive_entries_are_flagged(self):
        level = self.list_level([])
        flags = {e["name"]: e.get("is_archive") for e in level["entries"]}
        self.assertTrue(flags["mid.zip"])
        self.assertFalse(flags["readme.txt"])

    def test_drill_down_two_levels(self):
        level = self.list_level(["mid.zip"])
        self.assertEqual(
            sorted(e["name"] for e in level["entries"]), ["inner.zip", "mid-note.txt"]
        )
        self.assertEqual(level["nest_depth"], 1)

        level = self.list_level(["mid.zip", "inner.zip"])
        self.assertEqual([e["name"] for e in level["entries"]], ["深处的秘密.txt"])
        self.assertEqual(level["nest_depth"], 2)

    def test_cached_second_call(self):
        first = self.list_level(["mid.zip", "inner.zip"])
        second = self.list_level(["mid.zip", "inner.zip"])
        self.assertEqual(
            [e["name"] for e in first["entries"]], [e["name"] for e in second["entries"]]
        )

    def test_depth_limit(self):
        from unbox.errors import SecurityError

        with self.assertRaises(SecurityError) as caught:
            self.list_level(["a.zip", "b.zip", "c.zip", "d.zip"])
        self.assertEqual(caught.exception.code, "nest_too_deep")

    def test_startup_clears_materialised_files(self):
        import importlib

        self.list_level(["mid.zip", "inner.zip"])
        nested_root = os.path.join(self.dir, "tmp", "nested")
        self.assertTrue(os.listdir(nested_root))

        self.app.shutdown(2.0)
        for name in ("unbox.paths", "unbox.archive", "unbox.app"):
            importlib.reload(importlib.import_module(name))
        from unbox.app import Application

        app2 = Application()
        app2.startup()
        try:
            self.assertFalse(os.path.isdir(nested_root) and os.listdir(nested_root))
        finally:
            app2.shutdown(2.0)
