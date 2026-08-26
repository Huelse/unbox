"""encoding.py：zip 文件名编码探测。"""

import io
import os
import shutil
import tempfile
import unittest
import zipfile

import _bootstrap  # noqa: F401
import fixtures

from unbox import encoding


class DetectionTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="unbox-enc-")
        self.addCleanup(shutil.rmtree, self.dir, True)

    def _detect(self, names, enc):
        path = fixtures.legacy_encoded_zip(os.path.join(self.dir, "t.zip"), names, enc)
        with zipfile.ZipFile(path) as zf:
            return encoding.detect_zip(zf), zf.infolist()

    def test_gbk_simplified_chinese(self):
        detection, _ = self._detect(fixtures.GBK_NAMES, "gbk")
        self.assertEqual(detection.encoding, "gbk")

    def test_gbk_names_decode_correctly(self):
        detection, infos = self._detect(fixtures.GBK_NAMES, "gbk")
        decoded = [encoding.decode_name(i, detection.encoding) for i in infos]
        self.assertEqual(decoded, list(fixtures.GBK_NAMES))

    def test_big5_traditional_chinese(self):
        detection, infos = self._detect(fixtures.BIG5_NAMES, "big5")
        self.assertEqual(detection.encoding, "big5")
        decoded = [encoding.decode_name(i, detection.encoding) for i in infos]
        self.assertEqual(decoded, list(fixtures.BIG5_NAMES))

    def test_shift_jis_japanese(self):
        detection, infos = self._detect(fixtures.SJIS_NAMES, "shift_jis")
        self.assertEqual(detection.encoding, "shift_jis")
        decoded = [encoding.decode_name(i, detection.encoding) for i in infos]
        self.assertEqual(decoded, list(fixtures.SJIS_NAMES))

    def test_cyrillic_cp866(self):
        names = ["Документы/Отчет.docx", "Изображения/фото.jpg"]
        detection, infos = self._detect(names, "cp866")
        self.assertEqual(detection.encoding, "cp866")
        decoded = [encoding.decode_name(i, detection.encoding) for i in infos]
        self.assertEqual(decoded, names)

    def test_mixed_chinese_and_ascii(self):
        names = ["项目 v2 final/report 2024.pdf", "备份 backup.zip"]
        detection, infos = self._detect(names, "gbk")
        self.assertEqual(detection.encoding, "gbk")
        decoded = [encoding.decode_name(i, detection.encoding) for i in infos]
        self.assertEqual(decoded, names)

    def test_pure_ascii_is_utf8_with_full_confidence(self):
        path = fixtures.write_zip(
            os.path.join(self.dir, "a.zip"),
            [fixtures.ZipEntry(name=b"readme.txt"), fixtures.ZipEntry(name=b"src/main.c")],
        )
        with zipfile.ZipFile(path) as zf:
            detection = encoding.detect_zip(zf)
        self.assertEqual(detection.encoding, "utf-8")
        self.assertEqual(detection.confidence, 1.0)

    def test_utf8_flag_short_circuits(self):
        path = fixtures.utf8_flag_zip(os.path.join(self.dir, "u.zip"), ["中文目录/文件.txt"])
        with zipfile.ZipFile(path) as zf:
            detection = encoding.detect_zip(zf)
            self.assertTrue(detection.from_flag)
            self.assertEqual(detection.encoding, "utf-8")
            # 置了 UTF-8 位的条目不受用户强制编码影响
            self.assertEqual(
                encoding.decode_name(zf.infolist()[0], "gbk"), "中文目录/文件.txt"
            )

    def test_empty_zip(self):
        path = fixtures.write_zip(os.path.join(self.dir, "e.zip"), [])
        with zipfile.ZipFile(path) as zf:
            self.assertEqual(encoding.detect_zip(zf).encoding, "utf-8")

    def test_raw_name_bytes_roundtrip(self):
        raw = "中文.txt".encode("gbk")
        path = fixtures.write_zip(os.path.join(self.dir, "r.zip"), [fixtures.ZipEntry(name=raw)])
        with zipfile.ZipFile(path) as zf:
            self.assertEqual(encoding.raw_name_bytes(zf.infolist()[0]), raw)


class ScoringTest(unittest.TestCase):
    def test_correct_decode_beats_mojibake(self):
        good = encoding.score_text("工作文档/年度报告.docx", "gbk")
        bad = encoding.score_text("╣ñ╫≈╬─╡╡/─Ω╢╚▒¿╕µ.docx", "cp437")
        self.assertGreater(good, bad)

    def test_coherence_penalises_script_salad(self):
        # 成段的假名连贯度应接近满分；西里尔与拉丁逐字符交替是解错编码的典型形态
        self.assertGreater(encoding.coherence("ドキュメント"), 0.9)
        self.assertGreater(
            encoding.coherence("ドキュメント"), encoding.coherence("ГhГLГЕГБГУГg")
        )
        self.assertLess(encoding.coherence("ГhГLГЕГБГУГg"), 0.7)

    def test_common_characters_beat_rare_ones(self):
        # 同为 CJK，但生僻字组合应显著低分
        common = encoding.char_score("工作文档报告", "gbk")
        rare = encoding.char_score("僪僉儏儊儞僩", "gbk")
        self.assertGreater(common, rare)

    def test_replacement_char_is_heavily_penalised(self):
        self.assertLess(encoding.score_text("文件�名", "gbk"), 0.8)


if __name__ == "__main__":
    unittest.main()
