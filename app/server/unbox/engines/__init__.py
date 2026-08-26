"""压缩格式引擎。

每种格式由一个 :class:`unbox.engines.base.ArchiveEngine` 子类承担，
分工矩阵见 README §4。:func:`open_archive` 按格式与运行环境能力选择引擎。
"""

from __future__ import annotations

from typing import Optional

from .. import formats
from ..capabilities import Capabilities
from ..errors import EngineUnavailable, UnsupportedFormat
from .base import ArchiveEngine, Entry, ExtractionContext, ExtractResult, ArchiveInfo

__all__ = [
    "ArchiveEngine",
    "ArchiveInfo",
    "Entry",
    "ExtractionContext",
    "ExtractResult",
    "open_archive",
]


def open_archive(
    path: str,
    caps: Capabilities,
    format_id: Optional[str] = None,
    password: Optional[str] = None,
    encoding: Optional[str] = None,
) -> ArchiveEngine:
    """按格式挑选并构造引擎实例。"""
    format_id = format_id or formats.detect(path)
    if not format_id:
        raise UnsupportedFormat("无法识别该文件的压缩格式")

    engine_id = caps.engine_for(format_id)
    if engine_id is None:
        entry = caps.formats.get(format_id) or {}
        raise EngineUnavailable(
            "暂时无法处理 %s 格式：%s" % (formats.label(format_id), entry.get("note") or "缺少所需组件")
        )

    if engine_id == "zip":
        from .zip_engine import ZipEngine

        return ZipEngine(path, caps, format_id, password=password, encoding=encoding)
    if engine_id == "tar":
        from .tar_engine import TarEngine

        return TarEngine(path, caps, format_id)
    if engine_id == "single":
        from .tar_engine import SingleFileEngine

        return SingleFileEngine(path, caps, format_id)
    if engine_id in ("7z", "zstd"):
        from .sevenzip_engine import SevenZipEngine

        return SevenZipEngine(path, caps, format_id, password=password)
    if engine_id == "unrar":
        from .rar_engine import RarEngine

        return RarEngine(path, caps, format_id, password=password)

    raise EngineUnavailable("未知引擎：%s" % engine_id)
