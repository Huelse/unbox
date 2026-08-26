"""压缩格式识别。

扩展名只是提示，**最终以文件头魔数为准**：NAS 上改名的包很常见，而选错引擎会
把「加密的 7z」误报成「损坏的 zip」这类误导性错误。

分卷包的识别单独处理：``.001`` / ``.part1.rar`` / ``.z01`` / ``.r00`` 这些卷本身
的魔数不一定是首卷，需要按命名规则找到首卷再判定。
"""

from __future__ import annotations

import os
import re
from typing import List, NamedTuple, Optional


class Format(NamedTuple):
    """一种压缩格式。"""

    #: 稳定标识，API 与引擎注册表用它做 key
    id: str
    #: 中文显示名
    label: str
    #: 常见扩展名（小写、含点）
    extensions: tuple
    #: 是否是「单文件压缩」（无目录结构，解出来就一个文件）
    single_file: bool = False


FORMATS: List[Format] = [
    Format("zip", "ZIP", (".zip", ".zipx", ".jar", ".apk", ".epub", ".whl")),
    Format("7z", "7-Zip", (".7z",)),
    Format("rar", "RAR", (".rar",)),
    Format("tar", "TAR", (".tar",)),
    Format("tar.gz", "TAR.GZ", (".tar.gz", ".tgz", ".taz")),
    Format("tar.bz2", "TAR.BZ2", (".tar.bz2", ".tbz", ".tbz2", ".tb2")),
    Format("tar.xz", "TAR.XZ", (".tar.xz", ".txz")),
    Format("tar.zst", "TAR.ZST", (".tar.zst", ".tzst")),
    Format("gz", "GZIP", (".gz",), True),
    Format("bz2", "BZIP2", (".bz2",), True),
    Format("xz", "XZ", (".xz",), True),
    Format("lzma", "LZMA", (".lzma",), True),
    Format("zst", "ZSTD", (".zst",), True),
    Format("iso", "ISO 镜像", (".iso",)),
    Format("cab", "CAB", (".cab",)),
    Format("wim", "WIM", (".wim", ".swm", ".esd")),
    Format("dmg", "DMG", (".dmg",)),
    Format("rpm", "RPM", (".rpm",)),
    Format("deb", "DEB", (".deb",)),
    Format("arj", "ARJ", (".arj",)),
    Format("lzh", "LZH", (".lzh", ".lha")),
    Format("cpio", "CPIO", (".cpio",)),
    Format("vhd", "VHD", (".vhd", ".vhdx")),
    Format("split", "分卷压缩包", (".001",)),
]

_BY_ID = {f.id: f for f in FORMATS}

#: 扩展名 -> 格式 id。长扩展名（.tar.gz）优先于短的（.gz）
_BY_EXT = sorted(
    ((ext, fmt.id) for fmt in FORMATS for ext in fmt.extensions),
    key=lambda pair: -len(pair[0]),
)

#: 分卷命名规则：首卷判定用
_SPLIT_PATTERNS = (
    re.compile(r"^(?P<base>.+)\.(?P<num>\d{3,4})$", re.I),          # foo.7z.001
    re.compile(r"^(?P<base>.+)\.part(?P<num>\d+)\.rar$", re.I),      # foo.part1.rar
    re.compile(r"^(?P<base>.+)\.z(?P<num>\d{2,3})$", re.I),          # foo.z01（zip 分卷）
    re.compile(r"^(?P<base>.+)\.r(?P<num>\d{2,3})$", re.I),          # foo.r00（旧 rar 分卷）
)

_MAGIC = (
    (0, b"PK\x03\x04", "zip"),
    (0, b"PK\x05\x06", "zip"),   # 空 zip
    (0, b"PK\x07\x08", "zip"),   # 跨卷 zip
    (0, b"7z\xbc\xaf\x27\x1c", "7z"),
    (0, b"Rar!\x1a\x07\x00", "rar"),
    (0, b"Rar!\x1a\x07\x01\x00", "rar"),
    (0, b"\x1f\x8b", "gz"),
    (0, b"BZh", "bz2"),
    (0, b"\xfd7zXZ\x00", "xz"),
    (0, b"\x28\xb5\x2f\xfd", "zst"),
    (0, b"MSCF", "cab"),
    (0, b"MSWIM\x00\x00\x00", "wim"),
    (0, b"\xed\xab\xee\xdb", "rpm"),
    (0, b"!<arch>\ndebian", "deb"),
    (0, b"\x5d\x00\x00", "lzma"),
    (2, b"-lh", "lzh"),
    (0, b"\x60\xea", "arj"),
    (0, b"070701", "cpio"),
    (0, b"070707", "cpio"),
    (257, b"ustar", "tar"),
    (32769, b"CD001", "iso"),
)

#: 读取多少字节用于魔数判定（ISO 的 CD001 在 0x8001）
_SNIFF_SIZE = 32774

#: 内层容器映射：``x.tar.gz`` 先解 gz 再解 tar
TAR_COMPRESSED = {
    "tar.gz": "gz",
    "tar.bz2": "bz2",
    "tar.xz": "xz",
    "tar.zst": "zst",
}


def by_id(format_id: str) -> Optional[Format]:
    return _BY_ID.get(format_id)


def label(format_id: str) -> str:
    fmt = _BY_ID.get(format_id)
    return fmt.label if fmt else format_id


def from_extension(name: str) -> Optional[str]:
    """仅按文件名判定格式，命中最长扩展名。"""
    lowered = name.lower()
    for ext, format_id in _BY_EXT:
        if lowered.endswith(ext):
            return format_id
    return None


def split_volume_info(name: str):
    """若文件名符合分卷命名，返回 ``(基名, 卷号, 是否首卷)``，否则返回 ``None``。"""
    for index, pattern in enumerate(_SPLIT_PATTERNS):
        match = pattern.match(name)
        if not match:
            continue
        number = int(match.group("num"))
        base = match.group("base")
        if index == 0:
            return base, number, number == 1
        if index == 1:
            return base, number, number == 1
        if index == 2:
            # zip 分卷的**最后**一卷是 .zip，.z01 是第一卷数据；首卷入口仍是 .zip
            return base, number, False
        return base, number, False
    return None


def sniff(path: str) -> Optional[str]:
    """按魔数判定格式；读不到或不匹配返回 ``None``。"""
    try:
        with open(path, "rb") as fh:
            head = fh.read(_SNIFF_SIZE)
    except OSError:
        return None
    if not head:
        return None
    for offset, magic, format_id in _MAGIC:
        if head[offset:offset + len(magic)] == magic:
            return format_id
    return None


def detect(path: str, name: Optional[str] = None) -> Optional[str]:
    """综合判定压缩格式。

    优先级：
    1. ``.tar.*`` 组合扩展名（魔数只能看出外层的 gz/xz，看不出里面是 tar）；
    2. 文件头魔数；
    3. 扩展名兜底（例如内容不可读时）。
    """
    name = name or os.path.basename(path)
    ext_format = from_extension(name)

    if ext_format in TAR_COMPRESSED or ext_format == "tar":
        return ext_format

    magic_format = sniff(path)
    if magic_format is None:
        return ext_format

    # gz/bz2/xz/zst 外层里包着 tar 的情况：扩展名没写全时按单文件处理，
    # 由引擎在解开外层后发现是 tar 再切换，避免这里为判定读整个文件。
    if magic_format == "zip" and ext_format in ("zip", None):
        return "zip"
    if ext_format and ext_format != magic_format and _BY_ID.get(ext_format):
        # 扩展名与魔数冲突时以魔数为准，但 tar.* 已在上面处理
        return magic_format
    return magic_format or ext_format


def is_archive(path: str, name: Optional[str] = None, sniff_content: bool = False) -> bool:
    """是否是本应用能打开的压缩包。

    目录列表里对每个文件都读文件头代价太高，默认只看扩展名；
    单个文件被显式打开时再用 :func:`detect` 做魔数确认。
    """
    name = name or os.path.basename(path)
    if from_extension(name):
        return True
    if split_volume_info(name):
        return True
    if sniff_content:
        return sniff(path) is not None
    return False


def all_extensions() -> List[str]:
    """所有支持的扩展名（不含点），用于 ``app/ui/config`` 的 ``fileTypes``。"""
    seen = []
    for fmt in FORMATS:
        for ext in fmt.extensions:
            bare = ext.lstrip(".")
            if bare not in seen:
                seen.append(bare)
    return seen
