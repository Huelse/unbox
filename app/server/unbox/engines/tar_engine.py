"""tar 引擎（标准库 :mod:`tarfile`）与单文件压缩引擎。

安全说明：PEP 706 的 ``tarfile.data_filter`` 在 fnOS 自带的 Python 3.11.2 上
**可能不存在**。因此这里的做法是「自研校验永远执行，``data_filter`` 存在时叠加」
（README §7）——绝不把安全性寄托在系统补丁状态上。

单文件压缩（``.gz`` / ``.xz`` / ``.bz2`` / ``.lzma``）没有目录结构，
:class:`SingleFileEngine` 把它表示成只有一个条目的「压缩包」，
条目名按「去掉压缩扩展名」推导。
"""

from __future__ import annotations

import bz2
import gzip
import io
import lzma
import os
import tarfile
from typing import BinaryIO, Callable, Dict, List, Optional

from .. import formats
from ..errors import ArchiveBroken, UnsupportedFormat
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

log = get_logger("engine.tar")

#: tar 的读取模式：让 tarfile 自己按魔数判断外层压缩
_READ_MODE = "r:*"


def _normalize_member_name(name: str) -> str:
    """归一化 tar 条目名。

    只剥掉 GNU tar 习惯加的 ``./`` 前缀。注意不能用 ``lstrip("./")``——那是按
    字符集剥离，会把 ``../evil`` 悄悄变成 ``evil``，等于把穿越条目伪装成正常文件
    交给安全层，既掩盖了攻击也可能覆盖同名的正常文件。
    """
    normalized = name.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized or name


class TarEngine(ArchiveEngine):
    """标准库 tarfile 引擎，覆盖 tar / tar.gz / tar.bz2 / tar.xz。"""

    engine_id = "tarfile"

    def __init__(self, path: str, caps, format_id: str) -> None:
        super().__init__(path, caps, format_id)
        self._tar: Optional[tarfile.TarFile] = None
        self._entries: Optional[List[Entry]] = None
        self._members: Dict[str, tarfile.TarInfo] = {}

    @property
    def tar(self) -> tarfile.TarFile:
        if self._tar is None:
            try:
                self._tar = tarfile.open(self.path, _READ_MODE)
            except tarfile.ReadError as exc:
                raise ArchiveBroken("tar 文件已损坏或格式不支持：%s" % exc) from None
            except (OSError, EOFError) as exc:
                raise ArchiveBroken("无法打开压缩包：%s" % exc) from None
            self._apply_data_filter(self._tar)
        return self._tar

    @staticmethod
    def _apply_data_filter(tar: tarfile.TarFile) -> None:
        """在自研校验之外叠加 PEP 706 过滤器（存在时）。"""
        if hasattr(tarfile, "data_filter"):
            tar.extraction_filter = tarfile.data_filter  # type: ignore[attr-defined]

    def close(self) -> None:
        if self._tar is not None:
            self._tar.close()
            self._tar = None

    def list_entries(self) -> List[Entry]:
        if self._entries is not None:
            return self._entries

        entries: List[Entry] = []
        try:
            members = self.tar.getmembers()
        except tarfile.TarError as exc:
            raise ArchiveBroken("读取 tar 目录失败：%s" % exc) from None

        for member in members:
            name = _normalize_member_name(member.name)
            kind = self._classify(member)
            entry = Entry(
                name=name.rstrip("/") if kind == KIND_DIR else name,
                kind=kind,
                size=member.size if kind == KIND_FILE else 0,
                packed_size=0,  # tar 不记录单条目的压缩后大小
                mtime=int(member.mtime) if member.mtime else None,
                encrypted=False,  # tar 本身没有加密概念
                mode=member.mode & 0o7777,
                link_target=member.linkname or None,
            )
            entries.append(entry)
            self._members[entry.name] = member

        self._entries = entries
        return entries

    @staticmethod
    def _classify(member: tarfile.TarInfo) -> str:
        if member.isdir():
            return KIND_DIR
        if member.issym() or member.islnk():
            # 硬链接同样跳过：它能把目标目录外的文件「拉」进来
            return KIND_SYMLINK
        if member.isfile():
            return KIND_FILE
        return KIND_SPECIAL

    def info(self) -> ArchiveInfo:
        entries = self.list_entries()
        return ArchiveInfo(
            format=self.format_id,
            entry_count=len(entries),
            total_size=sum(e.size for e in entries),
            total_packed=self.archive_size,
            # tar.gz 是「先打包再整体压缩」，取任意条目都要从头解流，本质上就是固实包
            solid=self.format_id in formats.TAR_COMPRESSED,
            encrypted=False,
            header_encrypted=False,
            encoding_detected="utf-8",  # tar 的 PAX/GNU 头就是 UTF-8
            encoding_confidence=1.0,
            engine=self.engine_id,
        )

    def open_entry(self, entry: Entry) -> BinaryIO:
        member = self._members.get(entry.name)
        if member is None:
            self.list_entries()
            member = self._members.get(entry.name)
        if member is None:
            raise ArchiveBroken("压缩包内不存在该条目：%s" % entry.name)

        try:
            stream = self.tar.extractfile(member)
        except tarfile.TarError as exc:
            raise ArchiveBroken("读取条目失败：%s" % exc) from None
        if stream is None:
            raise UnsupportedFormat("该条目不是普通文件，无法读取内容")
        return stream


#: 单文件压缩格式 -> 打开函数
_SINGLE_OPENERS: Dict[str, Callable[[str], BinaryIO]] = {
    "gz": lambda path: gzip.open(path, "rb"),
    "bz2": lambda path: bz2.open(path, "rb"),
    "xz": lambda path: lzma.open(path, "rb"),
    "lzma": lambda path: lzma.open(path, "rb"),
}

#: 需要剥掉的压缩扩展名
_STRIP_SUFFIXES = (".gz", ".bz2", ".xz", ".lzma", ".zst")


class SingleFileEngine(ArchiveEngine):
    """``.gz`` / ``.bz2`` / ``.xz`` / ``.lzma`` 这类单文件压缩。"""

    engine_id = "single"

    def __init__(self, path: str, caps, format_id: str) -> None:
        super().__init__(path, caps, format_id)
        self._entries: Optional[List[Entry]] = None
        self._size: Optional[int] = None

    def _inner_name(self) -> str:
        base = os.path.basename(self.path)
        lowered = base.lower()
        for suffix in _STRIP_SUFFIXES:
            if lowered.endswith(suffix):
                return base[: -len(suffix)] or "解压后的文件"
        return base + ".out"

    def _uncompressed_size(self) -> int:
        """解出来有多大。

        gzip 的尾部有 4 字节的原始长度（对 >4GiB 会回绕，只当估算用）；
        其余格式没有这个字段，为了不把整包解一遍只报 0，由前端显示「未知」。
        """
        if self._size is not None:
            return self._size

        size = 0
        if self.format_id == "gz":
            try:
                with open(self.path, "rb") as fh:
                    fh.seek(-4, os.SEEK_END)
                    size = int.from_bytes(fh.read(4), "little")
            except OSError:
                size = 0
        self._size = size
        return size

    def list_entries(self) -> List[Entry]:
        if self._entries is None:
            try:
                mtime = int(os.path.getmtime(self.path))
            except OSError:
                mtime = None
            self._entries = [
                Entry(
                    name=self._inner_name(),
                    kind=KIND_FILE,
                    size=self._uncompressed_size(),
                    packed_size=self.archive_size,
                    mtime=mtime,
                    mode=0o644,
                )
            ]
        return self._entries

    def info(self) -> ArchiveInfo:
        entries = self.list_entries()
        return ArchiveInfo(
            format=self.format_id,
            entry_count=1,
            total_size=entries[0].size,
            total_packed=self.archive_size,
            solid=True,
            encoding_detected="utf-8",
            engine=self.engine_id,
        )

    def open_entry(self, entry: Entry) -> BinaryIO:
        opener = _SINGLE_OPENERS.get(self.format_id)
        if opener is None:
            raise UnsupportedFormat("不支持的单文件压缩格式：%s" % self.format_id)
        try:
            return opener(self.path)
        except (OSError, EOFError, lzma.LZMAError) as exc:
            raise ArchiveBroken("无法解压该文件：%s" % exc) from None
