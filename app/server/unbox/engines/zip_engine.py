"""zip 引擎（标准库 :mod:`zipfile`）。

按 README §4 的硬性要求：**必须**拿 ``ZipInfo`` 的原始文件名字节做编码探测，
禁止走 ``unzip`` 命令——外部命令拿不到原始字节，中文乱码就治不了。

标准库不支持 AES 加密的 zip（WinZip AES / 7-Zip 的 ``-mem=AES256``）。检出 AES
标记后由 :meth:`ZipEngine.needs_sevenzip` 告知上层切到 7zz 引擎。
"""

from __future__ import annotations

import os
import stat
import zipfile
from typing import BinaryIO, List, Optional

from .. import encoding as encoding_module
from ..errors import ArchiveBroken, PasswordRequired, PasswordWrong, UnsupportedFormat
from ..log import get as get_logger
from .base import (
    KIND_DIR,
    KIND_FILE,
    KIND_SPECIAL,
    KIND_SYMLINK,
    ArchiveEngine,
    ArchiveInfo,
    Entry,
)

log = get_logger("engine.zip")

#: zip 通用位标记：条目已加密
FLAG_ENCRYPTED = 0x1
#: WinZip AES 使用的压缩方法编号
METHOD_AES = 99


class ZipEngine(ArchiveEngine):
    """标准库 zipfile 引擎。"""

    engine_id = "zipfile"

    def __init__(
        self,
        path: str,
        caps,
        format_id: str,
        password: Optional[str] = None,
        encoding: Optional[str] = None,
    ) -> None:
        super().__init__(path, caps, format_id)
        self.password = password
        self._forced_encoding = encoding
        self._zip: Optional[zipfile.ZipFile] = None
        self._entries: Optional[List[Entry]] = None
        self._detection: Optional[encoding_module.Detection] = None
        self._info_by_name: dict = {}
        self._uses_aes = False

    # -- 底层句柄 -----------------------------------------------------------

    @property
    def zip(self) -> zipfile.ZipFile:
        if self._zip is None:
            try:
                self._zip = zipfile.ZipFile(self.path, "r")
            except zipfile.BadZipFile as exc:
                raise ArchiveBroken("zip 文件已损坏或不是有效的 zip：%s" % exc) from None
            except OSError as exc:
                raise ArchiveBroken("无法打开压缩包：%s" % exc) from None
        return self._zip

    def close(self) -> None:
        if self._zip is not None:
            self._zip.close()
            self._zip = None

    # -- 编码 ---------------------------------------------------------------

    @property
    def detection(self) -> encoding_module.Detection:
        if self._detection is None:
            self._detection = encoding_module.detect_zip(self.zip)
        return self._detection

    @property
    def encoding(self) -> str:
        """用户显式指定的编码优先于自动探测。"""
        return self._forced_encoding or self.detection.encoding

    # -- 条目 ---------------------------------------------------------------

    def needs_sevenzip(self) -> bool:
        """是否必须切到 7zz（标准库无法处理 AES 加密的 zip）。"""
        self.list_entries()
        return self._uses_aes

    def list_entries(self) -> List[Entry]:
        if self._entries is not None:
            return self._entries

        entries: List[Entry] = []
        selected_encoding = self.encoding
        for info in self.zip.infolist():
            name = encoding_module.decode_name(info, selected_encoding)
            name = name.replace("\\", "/")
            if info.compress_type == METHOD_AES:
                self._uses_aes = True

            mode = (info.external_attr >> 16) & 0xFFFF
            kind = self._classify(info, name, mode)
            entry = Entry(
                name=name.rstrip("/") if kind == KIND_DIR else name,
                kind=kind,
                size=info.file_size,
                packed_size=info.compress_size,
                mtime=self._mtime(info),
                encrypted=bool(info.flag_bits & FLAG_ENCRYPTED),
                mode=mode & 0o7777,
                crc=info.CRC,
            )
            entries.append(entry)
            self._info_by_name[entry.name] = info

        self._entries = entries
        return entries

    @staticmethod
    def _classify(info: zipfile.ZipInfo, name: str, mode: int) -> str:
        if info.is_dir() or name.endswith("/"):
            return KIND_DIR
        if mode and stat.S_ISLNK(mode):
            return KIND_SYMLINK
        if mode and stat.S_IFMT(mode) not in (0, stat.S_IFREG):
            return KIND_SPECIAL
        return KIND_FILE

    @staticmethod
    def _mtime(info: zipfile.ZipInfo) -> Optional[int]:
        try:
            import time

            return int(time.mktime(tuple(info.date_time) + (0, 0, -1)))
        except (ValueError, OverflowError, TypeError):
            return None

    def info(self) -> ArchiveInfo:
        entries = self.list_entries()
        detection = self.detection
        return ArchiveInfo(
            format=self.format_id,
            entry_count=len(entries),
            total_size=sum(e.size for e in entries),
            total_packed=sum(e.packed_size for e in entries),
            solid=False,  # zip 每个条目独立压缩，随机读取很快
            encrypted=any(e.encrypted for e in entries),
            header_encrypted=False,  # zip 的中央目录从不加密
            encoding_detected=self.encoding,
            encoding_confidence=1.0 if self._forced_encoding else detection.confidence,
            encoding_scores=detection.scores,
            engine=self.engine_id,
        )

    # -- 读取 ---------------------------------------------------------------

    def open_entry(self, entry: Entry) -> BinaryIO:
        info = self._info_by_name.get(entry.name)
        if info is None:
            self.list_entries()
            info = self._info_by_name.get(entry.name)
        if info is None:
            raise ArchiveBroken("压缩包内不存在该条目：%s" % entry.name)

        if info.compress_type == METHOD_AES:
            raise UnsupportedFormat("该 zip 使用 AES 加密，需要 7zz 组件处理")

        password = self.password.encode("utf-8") if self.password else None
        if entry.encrypted and not password:
            raise PasswordRequired()

        try:
            return self.zip.open(info, "r", pwd=password)
        except RuntimeError as exc:
            # zipfile 对密码错误抛的是 RuntimeError，文案里带 "password"
            message = str(exc).lower()
            if "password" in message:
                raise (PasswordRequired() if not password else PasswordWrong()) from None
            raise ArchiveBroken("读取条目失败：%s" % exc) from None
        except zipfile.BadZipFile as exc:
            raise ArchiveBroken("条目数据已损坏：%s" % exc) from None
        except NotImplementedError as exc:
            raise UnsupportedFormat("不支持该 zip 使用的压缩方法：%s" % exc) from None

    def verify_password(self, password: str) -> bool:
        """尝试用给定密码解开第一个加密条目的头部，验证密码是否正确。"""
        entries = [e for e in self.list_entries() if e.encrypted and e.kind == KIND_FILE]
        if not entries:
            return True
        previous = self.password
        self.password = password
        try:
            with self.open_entry(entries[0]) as stream:
                stream.read(1)
            return True
        except (PasswordWrong, PasswordRequired, ArchiveBroken):
            return False
        finally:
            self.password = previous
