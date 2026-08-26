"""测试夹具生成器（不提交任何二进制样本，全部按需构造）。

:mod:`zipfile` 无法生成「文件名是 GBK 原始字节且不置 UTF-8 标志位」的包——
只要 ``ZipInfo.filename`` 含非 ASCII 字符，它就会自动按 UTF-8 编码并置位。
而这恰恰是要测的场景，所以这里按 ZIP 规范手写字节。
"""

from __future__ import annotations

import io
import os
import struct
import tarfile
import time
import zlib
from typing import List, NamedTuple, Optional, Sequence

_LOCAL_SIG = 0x04034B50
_CENTRAL_SIG = 0x02014B50
_EOCD_SIG = 0x06054B50

#: zip 通用位标记：文件名为 UTF-8
UTF8_FLAG = 0x800

#: zip 外部属性里的 unix mode 在高 16 位
_S_IFLNK = 0o120000
_S_IFREG = 0o100000
_S_IFDIR = 0o040000


class ZipEntry(NamedTuple):
    """一个待写入的 zip 条目。"""

    #: 文件名的**原始字节**（想测 GBK 就传 GBK 编码后的字节）
    name: bytes
    data: bytes = b""
    #: 是否置 UTF-8 标志位
    utf8_flag: bool = False
    #: 0=存储 8=deflate
    method: int = 8
    #: unix 权限位（不含文件类型）
    mode: int = 0o644
    is_dir: bool = False
    is_symlink: bool = False


def _dos_time(timestamp: Optional[float] = None):
    parts = time.localtime(timestamp or time.time())
    dos_date = ((parts.tm_year - 1980) << 9) | (parts.tm_mon << 5) | parts.tm_mday
    dos_time = (parts.tm_hour << 11) | (parts.tm_min << 5) | (parts.tm_sec // 2)
    return dos_time, dos_date


def build_zip(entries: Sequence[ZipEntry]) -> bytes:
    """按 ZIP 规范手写一个包，返回完整字节。"""
    out = io.BytesIO()
    central: List[bytes] = []
    dos_time, dos_date = _dos_time()

    for entry in entries:
        name = entry.name
        if entry.is_dir and not name.endswith(b"/"):
            name += b"/"

        raw = entry.data
        if entry.is_dir:
            raw = b""
        crc = zlib.crc32(raw) & 0xFFFFFFFF
        method = 0 if (entry.is_dir or entry.is_symlink) else entry.method
        if method == 8:
            compressor = zlib.compressobj(6, zlib.DEFLATED, -15)
            payload = compressor.compress(raw) + compressor.flush()
        else:
            payload = raw

        flags = UTF8_FLAG if entry.utf8_flag else 0
        offset = out.tell()
        out.write(
            struct.pack(
                "<IHHHHHIIIHH",
                _LOCAL_SIG, 20, flags, method, dos_time, dos_date,
                crc, len(payload), len(raw), len(name), 0,
            )
        )
        out.write(name)
        out.write(payload)

        if entry.is_symlink:
            file_type = _S_IFLNK
            mode = 0o777
        elif entry.is_dir:
            file_type = _S_IFDIR
            mode = entry.mode or 0o755
        else:
            file_type = _S_IFREG
            mode = entry.mode
        external_attr = ((file_type | mode) << 16) | (0x10 if entry.is_dir else 0)

        central.append(
            struct.pack(
                "<IHHHHHHIIIHHHHHII",
                _CENTRAL_SIG, 0x031E, 20, flags, method, dos_time, dos_date,
                crc, len(payload), len(raw), len(name), 0, 0, 0, 0,
                external_attr, offset,
            )
            + name
        )

    cd_offset = out.tell()
    for record in central:
        out.write(record)
    cd_size = out.tell() - cd_offset
    out.write(
        struct.pack(
            "<IHHHHIIH", _EOCD_SIG, 0, 0, len(entries), len(entries), cd_size, cd_offset, 0
        )
    )
    return out.getvalue()


def write_zip(path: str, entries: Sequence[ZipEntry]) -> str:
    with open(path, "wb") as fh:
        fh.write(build_zip(entries))
    return path


# -- 具体样本 ---------------------------------------------------------------


GBK_NAMES = [
    "工作文档/年度报告.docx",
    "工作文档/预算表 (最终版).xlsx",
    "图片/风景照片.jpg",
    "说明文件.txt",
]

BIG5_NAMES = [
    "專案文件/年度報告.docx",
    "圖片/風景照片.jpg",
    "說明檔案.txt",
]

SJIS_NAMES = [
    "ドキュメント/報告書.docx",
    "画像/写真.jpg",
    "説明ファイル.txt",
]


def legacy_encoded_zip(path: str, names: Sequence[str], encoding: str) -> str:
    """生成「文件名为指定编码原始字节 + 不置 UTF-8 位」的 zip。"""
    entries = [
        ZipEntry(name=name.encode(encoding), data=("内容 %d" % index).encode("utf-8"))
        for index, name in enumerate(names)
    ]
    return write_zip(path, entries)


def utf8_flag_zip(path: str, names: Sequence[str]) -> str:
    """生成置了 UTF-8 标志位的 zip。"""
    entries = [
        ZipEntry(name=name.encode("utf-8"), data=b"hello", utf8_flag=True) for name in names
    ]
    return write_zip(path, entries)


def traversal_zip(path: str) -> str:
    """含路径穿越条目的恶意 zip。"""
    return write_zip(
        path,
        [
            ZipEntry(name=b"safe.txt", data=b"ok"),
            ZipEntry(name=b"../escaped.txt", data=b"pwned"),
            ZipEntry(name=b"a/b/../../../escaped2.txt", data=b"pwned"),
            ZipEntry(name=b"/absolute.txt", data=b"pwned"),
            ZipEntry(name=b"..\\windows\\evil.txt", data=b"pwned"),
        ],
    )


def symlink_zip(path: str) -> str:
    """含符号链接条目的 zip（链接目标指向 /etc/passwd）。"""
    return write_zip(
        path,
        [
            ZipEntry(name=b"normal.txt", data=b"ok"),
            ZipEntry(name=b"link", data=b"/etc/passwd", is_symlink=True),
        ],
    )


def bomb_zip(path: str, uncompressed_mb: int = 64) -> str:
    """高压缩比样本：全零数据 deflate 后体积极小。"""
    payload = b"\0" * (uncompressed_mb * 1024 * 1024)
    return write_zip(path, [ZipEntry(name=b"bomb.bin", data=payload)])


def symlink_tar(path: str) -> str:
    """含符号链接、硬链接与设备条目的 tar。"""
    with tarfile.open(path, "w") as tar:
        payload = b"hello"
        info = tarfile.TarInfo("normal.txt")
        info.size = len(payload)
        tar.addfile(info, io.BytesIO(payload))

        link = tarfile.TarInfo("passwd-link")
        link.type = tarfile.SYMTYPE
        link.linkname = "/etc/passwd"
        tar.addfile(link)

        hard = tarfile.TarInfo("hard-link")
        hard.type = tarfile.LNKTYPE
        hard.linkname = "normal.txt"
        tar.addfile(hard)

        dev = tarfile.TarInfo("null-device")
        dev.type = tarfile.CHRTYPE
        dev.devmajor = 1
        dev.devminor = 3
        tar.addfile(dev)
    return path


def traversal_tar(path: str) -> str:
    """含路径穿越条目的 tar。"""
    with tarfile.open(path, "w") as tar:
        payload = b"pwned"
        for name in ("../escaped.txt", "/absolute.txt", "a/../../escaped2.txt"):
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            tar.addfile(info, io.BytesIO(payload))
        ok = tarfile.TarInfo("safe.txt")
        ok.size = 2
        tar.addfile(ok, io.BytesIO(b"ok"))
    return path


def normal_tar(path: str, mode: str = "w:gz") -> str:
    """结构正常的 tar（可带压缩），用于列目录与解压的正向用例。"""
    with tarfile.open(path, mode) as tar:
        for name, content in (
            ("proj/README.md", b"# demo"),
            ("proj/src/main.c", b"int main(){return 0;}"),
            ("proj/中文说明.txt", "内容".encode("utf-8")),
        ):
            info = tarfile.TarInfo(name)
            info.size = len(content)
            info.mode = 0o644
            tar.addfile(info, io.BytesIO(content))
        directory = tarfile.TarInfo("proj/empty")
        directory.type = tarfile.DIRTYPE
        directory.mode = 0o755
        tar.addfile(directory)
    return path


def setuid_tar(path: str) -> str:
    """含 setuid 位的 tar，验证权限位被剥离。"""
    with tarfile.open(path, "w") as tar:
        payload = b"#!/bin/sh\n"
        info = tarfile.TarInfo("evil-suid")
        info.size = len(payload)
        info.mode = 0o4755
        tar.addfile(info, io.BytesIO(payload))
    return path


def normal_zip(path: str) -> str:
    """结构正常的 UTF-8 zip，用于正向用例。"""
    return write_zip(
        path,
        [
            ZipEntry(name="proj/".encode("utf-8"), is_dir=True, utf8_flag=True),
            ZipEntry(name="proj/README.md".encode("utf-8"), data=b"# demo", utf8_flag=True),
            ZipEntry(name="proj/src/main.c".encode("utf-8"), data=b"int main(){}", utf8_flag=True),
            ZipEntry(name="proj/中文.txt".encode("utf-8"), data="内容".encode("utf-8"), utf8_flag=True),
        ],
    )
