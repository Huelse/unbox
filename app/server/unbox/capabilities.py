"""运行环境能力探测（``/api/capabilities``）。

启动时探测一次并缓存：哪些格式可列、可预览、可解压，取决于标准库模块与外部
二进制是否就位。前端据此禁用不可用的入口，而不是让用户点了才报错。

探测项：

- 自带 ``bin/7zz``（官方 7-Zip Linux 静态版，按架构打包）
- 系统 ``unrar``（rar5 支持要看版本，缺失则整体切 7zz）
- 系统 ``zstd``（``tar.zst`` 的管道方案，缺失则切 7zz）
- 标准库 ``zlib`` / ``bz2`` / ``lzma``（发行版可能裁剪）
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
from typing import Dict, List, NamedTuple, Optional

from . import formats, paths, security
from .log import get as get_logger

log = get_logger("capabilities")

#: 探测子进程的超时（秒）
PROBE_TIMEOUT = 10


class Tool(NamedTuple):
    name: str
    path: Optional[str]
    version: Optional[str]

    @property
    def available(self) -> bool:
        return self.path is not None


def _run_version(argv: List[str]) -> Optional[str]:
    try:
        completed = subprocess.run(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=PROBE_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log.debug("探测 %s 失败：%s", argv[0], exc)
        return None
    return completed.stdout.decode("utf-8", "replace")


def find_7z() -> Optional[str]:
    """定位 7zz：优先自带二进制，其次系统安装（README §4）。"""
    bundled = os.path.join(paths.BIN_DIR, "7zz")
    if os.access(bundled, os.X_OK):
        return bundled
    for name in ("7zz", "7z", "7za"):
        found = shutil.which(name)
        if found:
            return found
    return None


def _probe_7z() -> Tool:
    path = find_7z()
    if not path:
        return Tool("7zz", None, None)
    output = _run_version([path, "i"]) or ""
    match = re.search(r"7-Zip.*?(\d+\.\d+)", output)
    return Tool("7zz", path, match.group(1) if match else None)


def _probe_unrar() -> Tool:
    path = shutil.which("unrar")
    if not path:
        return Tool("unrar", None, None)
    output = _run_version([path]) or ""
    match = re.search(r"UNRAR\s+(\d+\.\d+)", output, re.I)
    return Tool("unrar", path, match.group(1) if match else None)


def _probe_zstd() -> Tool:
    path = shutil.which("zstd")
    if not path:
        return Tool("zstd", None, None)
    output = _run_version([path, "--version"]) or ""
    match = re.search(r"v(\d+\.\d+\.\d+)", output)
    return Tool("zstd", path, match.group(1) if match else None)


def _stdlib_modules() -> Dict[str, bool]:
    result = {}
    for module in ("zlib", "bz2", "lzma"):
        try:
            __import__(module)
            result[module] = True
        except ImportError:
            result[module] = False
            log.warning("标准库模块 %s 不可用，相关格式将降级到 7zz", module)
    return result


class Capabilities:
    """探测结果的只读快照。"""

    def __init__(self) -> None:
        self.seven_zip = _probe_7z()
        self.unrar = _probe_unrar()
        self.zstd = _probe_zstd()
        self.modules = _stdlib_modules()
        self.has_tar_data_filter = self._probe_tar_filter()
        self.formats = self._build_format_table()
        log.info(
            "能力探测完成：7zz=%s(%s) unrar=%s(%s) zstd=%s data_filter=%s",
            self.seven_zip.path,
            self.seven_zip.version,
            self.unrar.path,
            self.unrar.version,
            self.zstd.path,
            self.has_tar_data_filter,
        )

    @staticmethod
    def _probe_tar_filter() -> bool:
        """PEP 706 的 ``tarfile.data_filter`` 是否存在。

        存在时叠加使用；不存在时完全依赖 :mod:`unbox.security` 的自研校验
        （README §7：自研校验永远执行，不依赖系统补丁状态）。
        """
        import tarfile

        return hasattr(tarfile, "data_filter")

    def _build_format_table(self) -> Dict[str, dict]:
        """每种格式的可用性与承担它的引擎。"""
        has_7z = self.seven_zip.available
        has_unrar = self.unrar.available
        has_zstd = self.zstd.available
        table: Dict[str, dict] = {}

        def put(format_id: str, engine: Optional[str], note: str = "") -> None:
            table[format_id] = {
                "label": formats.label(format_id),
                "engine": engine,
                "available": engine is not None,
                "note": note,
            }

        put("zip", "zip")  # 标准库，AES 加密时内部切 7zz
        if not has_7z:
            table["zip"]["note"] = "AES 加密的 zip 需要 7zz，当前不可用"

        put("tar", "tar")
        for tar_format, codec in formats.TAR_COMPRESSED.items():
            if codec == "gz":
                engine = "tar" if self.modules.get("zlib") else ("7z" if has_7z else None)
            elif codec == "bz2":
                engine = "tar" if self.modules.get("bz2") else ("7z" if has_7z else None)
            elif codec == "xz":
                engine = "tar" if self.modules.get("lzma") else ("7z" if has_7z else None)
            else:  # zst：标准库没有，靠系统 zstd 或 7zz
                engine = "zstd" if has_zstd else ("7z" if has_7z else None)
            put(tar_format, engine)

        put("gz", "single" if self.modules.get("zlib") else ("7z" if has_7z else None))
        put("bz2", "single" if self.modules.get("bz2") else ("7z" if has_7z else None))
        put("xz", "single" if self.modules.get("lzma") else ("7z" if has_7z else None))
        put("lzma", "single" if self.modules.get("lzma") else ("7z" if has_7z else None))
        put("zst", "zstd" if has_zstd else ("7z" if has_7z else None))

        # RAR 优先用自带 7zz：随包分发、版本已知、rar5 支持完整，且与其他格式共用
        # 同一条经过测试的代码路径。系统 unrar 版本未知（可能是不支持 rar5 的
        # unrar-free），只在 7zz 缺失时兜底。详见 docs/TASKS.md 的 D13。
        if has_7z:
            put("rar", "7z")
        elif has_unrar:
            put("rar", "unrar", "使用系统 unrar 处理")
        else:
            put("rar", None, "需要 7zz 或 unrar")

        for format_id in ("7z", "iso", "cab", "wim", "dmg", "rpm", "deb", "arj", "lzh", "cpio", "vhd", "split"):
            put(format_id, "7z" if has_7z else None, "" if has_7z else "需要 7zz")

        return table

    def engine_for(self, format_id: str) -> Optional[str]:
        entry = self.formats.get(format_id)
        return entry["engine"] if entry else None

    def to_dict(self) -> dict:
        return {
            "formats": self.formats,
            "engines": {
                "7zz": self.seven_zip.version if self.seven_zip.available else None,
                "unrar": self.unrar.version if self.unrar.available else None,
                "zstd": self.zstd.version if self.zstd.available else None,
            },
            "stdlib": self.modules,
            "tar_data_filter": self.has_tar_data_filter,
            "nest_depth_limit": security.MAX_NEST_DEPTH,
            "dev_mode": paths.is_dev_mode(),
        }


_instance: Optional[Capabilities] = None
_lock = threading.Lock()


def get() -> Capabilities:
    """进程级单例，首次调用时执行探测。"""
    global _instance
    if _instance is None:
        with _lock:
            if _instance is None:
                _instance = Capabilities()
    return _instance
