"""安全校验层 —— 所有写盘与读盘路径的唯一入口。

本模块是整个应用**最高优先级**的部分：任何解压写盘操作都必须先经过
:func:`validate_dest`，任何读取 NAS 上用户文件的操作都必须先经过
:func:`validate_read_path`。校验逻辑完全自研，不依赖 ``tarfile.data_filter``
是否存在（3.11.2 上可能缺失），存在时叠加使用而非替代。

覆盖的攻击面：

1. **路径穿越**：``../``、绝对路径、Windows 盘符、``\\`` 分隔符、UNC 路径、NUL 字节。
2. **链接逃逸**：符号链接 / 硬链接条目默认跳过并记入任务警告，不写入磁盘。
3. **解压炸弹**：落盘前按声明大小对比可用空间；落盘中按「膨胀比 + 绝对量」双阈值中止。
4. **嵌套炸弹**：嵌套压缩包预览深度上限。
"""

from __future__ import annotations

import os
import shutil
import stat
from typing import Iterable, List, NamedTuple, Optional, Sequence

from .errors import Forbidden, SecurityError

#: 嵌套压缩包预览的最大深度（README §7）
MAX_NEST_DEPTH = 3
#: 单个条目名的最大长度，超长名多为构造的攻击载荷
MAX_ENTRY_NAME_LEN = 4096
#: 单个路径段的最大长度（多数文件系统上限 255 字节）
MAX_SEGMENT_LEN = 255

def _env_int(name: str, default: int) -> int:
    """允许用环境变量覆盖阈值：小内存/小容量设备可以调得更严。"""
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


#: 炸弹判定：膨胀比阈值（解出字节 / 压缩包字节）
BOMB_RATIO = _env_int("UNBOX_BOMB_RATIO", 200)
#: 炸弹判定：低于该已写出量不判定，避免误伤小包（1 GiB）
BOMB_MIN_WRITTEN = _env_int("UNBOX_BOMB_MIN_WRITTEN", 1024 * 1024 * 1024)
#: 炸弹检查的采样间隔（64 MiB）
BOMB_CHECK_INTERVAL = 64 * 1024 * 1024
#: 目标磁盘需保留的余量，避免把卷写满（256 MiB）
DISK_HEADROOM = 256 * 1024 * 1024

#: 子进程 nice 值，避免解压把机械盘和 CPU 打满影响 NAS 其他服务
SUBPROCESS_NICE = 10
#: 列目录类子进程的超时（秒）
LIST_TIMEOUT = 120


class UnsafeEntry(NamedTuple):
    """被安全层拒绝或跳过的条目，用于汇总到任务警告列表。"""

    name: str
    reason: str


def _reject(name: str, reason: str) -> "SecurityError":
    return SecurityError("条目 %r 未通过安全校验：%s" % (name, reason), detail={"entry": name})


def sanitize_entry_name(entry_name: str) -> str:
    """把压缩包内的条目名归一化成安全的相对路径。

    只做**纯字符串**层面的判定，不接触文件系统，便于单测覆盖。
    返回以 ``/`` 分隔的相对路径；任何可疑形态直接抛 :class:`SecurityError`。
    """
    if not entry_name or not entry_name.strip():
        raise _reject(entry_name, "条目名为空")
    if len(entry_name) > MAX_ENTRY_NAME_LEN:
        raise _reject(entry_name[:64] + "...", "条目名过长")
    if "\x00" in entry_name:
        raise _reject(entry_name, "条目名包含 NUL 字节")

    # Windows 生成的包可能用反斜杠作分隔符，统一按分隔符处理而非普通字符，
    # 否则 "..\\..\\etc" 会被当成单个文件名逃过 '..' 检查。
    normalized = entry_name.replace("\\", "/")

    # 盘符（C:\ / C:/ / 甚至 C:file）与 UNC 路径
    if len(normalized) >= 2 and normalized[1] == ":" and normalized[0].isalpha():
        raise _reject(entry_name, "包含 Windows 盘符")
    if normalized.startswith("//"):
        raise _reject(entry_name, "包含 UNC 路径")

    segments: List[str] = []
    for segment in normalized.split("/"):
        if segment in ("", "."):
            # 前导 '/'、重复 '/'、'./' 一律剥离
            continue
        if segment == "..":
            raise _reject(entry_name, "包含上级目录引用")
        if len(segment.encode("utf-8", "surrogateescape")) > MAX_SEGMENT_LEN:
            raise _reject(entry_name, "路径段过长")
        # 控制字符在文件名里没有正当用途，且可用于终端转义注入
        if any(ord(ch) < 32 for ch in segment):
            raise _reject(entry_name, "路径段包含控制字符")
        segments.append(segment)

    if not segments:
        raise _reject(entry_name, "归一化后为空路径")

    return "/".join(segments)


def validate_dest(entry_name: str, dest_dir: str) -> str:
    """返回校验后的绝对落盘路径，非法则抛 :class:`SecurityError`。

    :param entry_name: 压缩包内的条目名（可能含恶意构造）
    :param dest_dir:   用户选定的解压根目录
    """
    relative = sanitize_entry_name(entry_name)

    dest_root = os.path.realpath(dest_dir)
    candidate = os.path.join(dest_root, *relative.split("/"))

    # realpath 会解析掉已存在部分的符号链接：若目标目录内已有指向外部的链接，
    # 这一步能把逃逸暴露出来。
    resolved = os.path.realpath(candidate)
    if resolved != dest_root and not resolved.startswith(dest_root + os.sep):
        raise _reject(entry_name, "解析后落在目标目录之外")

    return resolved


def is_link_entry(mode: int) -> bool:
    """按 POSIX mode 判断是否为符号链接条目。"""
    return stat.S_ISLNK(mode)


def classify_special(entry_name: str, mode: int) -> Optional[str]:
    """识别不应写盘的特殊条目类型，返回中文原因；普通条目返回 ``None``。

    设备文件、FIFO、套接字既无实际用途又可能被用于提权，一律跳过。
    """
    if stat.S_ISLNK(mode):
        return "符号链接（已跳过）"
    if stat.S_ISCHR(mode) or stat.S_ISBLK(mode):
        return "设备文件（已跳过）"
    if stat.S_ISFIFO(mode):
        return "命名管道（已跳过）"
    if stat.S_ISSOCK(mode):
        return "套接字（已跳过）"
    return None


def safe_file_mode(mode: int) -> int:
    """剥掉 setuid/setgid/sticky，并保证属主可读写。

    压缩包里的权限位来自不可信来源，setuid 位在解压后即为提权原语。
    """
    mode &= 0o777
    mode |= 0o600
    return mode


def check_free_space(dest_dir: str, declared_total: int) -> None:
    """任务开始前按声明的解压总大小检查可用空间。"""
    if declared_total <= 0:
        return
    try:
        usage = shutil.disk_usage(dest_dir)
    except OSError as exc:
        raise SecurityError("无法读取目标目录的磁盘信息：%s" % exc) from None

    needed = declared_total + DISK_HEADROOM
    if usage.free < needed:
        raise SecurityError(
            "目标位置空间不足：需要约 %s，当前可用 %s"
            % (human_size(declared_total), human_size(usage.free)),
            code="no_space",
            detail={"required": declared_total, "free": usage.free},
        )


class BombGuard:
    """解压过程中的炸弹监测。

    判定条件（README §7）：膨胀比 ``写出量 / 压缩包大小 > 200``
    **且** 已写出量 > 1 GiB。两个条件同时满足才中止，避免误伤本来就高压缩比的
    小文件（例如全零镜像）。
    """

    def __init__(
        self,
        archive_size: int,
        ratio: int = BOMB_RATIO,
        min_written: int = BOMB_MIN_WRITTEN,
        check_interval: Optional[int] = None,
    ) -> None:
        self.archive_size = max(int(archive_size), 1)
        self.ratio = ratio
        self.min_written = min_written
        # 采样间隔不能大于判定下限，否则阈值调低后第一个采样点永远到不了，
        # 判定形同虚设（把下限调到 4MiB 而间隔仍是 64MiB 时就是这样）。
        self.check_interval = check_interval or max(1, min(BOMB_CHECK_INTERVAL, min_written))
        self.written = 0
        self._next_check = self.check_interval

    def add(self, nbytes: int) -> None:
        """累计写出字节数，越过采样点时执行判定。"""
        self.written += nbytes
        if self.written >= self._next_check:
            self._next_check = self.written + self.check_interval
            self.check()

    def check(self) -> None:
        if self.written <= self.min_written:
            return
        if self.written / self.archive_size > self.ratio:
            raise SecurityError(
                "疑似解压炸弹：已写出 %s，为压缩包体积的 %d 倍以上，任务已中止"
                % (human_size(self.written), self.ratio),
                code="bomb_suspected",
                detail={"written": self.written, "archive_size": self.archive_size},
            )


def check_nest_depth(depth: int) -> None:
    """嵌套压缩包预览深度校验。"""
    if depth > MAX_NEST_DEPTH:
        raise SecurityError(
            "嵌套压缩包层数超过 %d 层，已停止展开" % MAX_NEST_DEPTH,
            code="nest_too_deep",
        )


def normalize_roots(roots: Iterable[str]) -> List[str]:
    """把授权根目录列表归一化为去重后的 realpath 列表。"""
    seen = []
    for root in roots:
        if not root:
            continue
        real = os.path.realpath(root)
        if real not in seen:
            seen.append(real)
    return seen


def is_within(path: str, roots: Sequence[str]) -> bool:
    """``path``（已 realpath）是否位于任一授权根之下。"""
    for root in roots:
        if path == root or path.startswith(root + os.sep):
            return True
    return False


def validate_read_path(path: str, roots: Sequence[str]) -> str:
    """校验一个用户提供的 NAS 路径是否允许读取，返回 realpath。

    ``roots`` 为当前用户授权给本应用的目录（``TRIM_DATA_ACCESSIBLE_PATHS`` 与
    ``trim.file.getUserAccessibleFolders`` 的并集）。空列表表示尚未授权，直接拒绝。
    """
    if not path or not path.startswith("/"):
        raise Forbidden("路径必须是以 / 开头的绝对路径")
    if "\x00" in path:
        raise Forbidden("路径包含非法字符")

    real = os.path.realpath(path)
    if not roots:
        raise Forbidden(
            "尚未授权任何目录。请在应用内选择需要访问的文件或目录完成授权。",
            code="no_authorized_path",
        )
    if not is_within(real, list(roots)):
        raise Forbidden(
            "该路径未授权给 Unbox。请先在应用内对它所在的目录完成授权。",
            code="path_not_authorized",
            detail={"path": path},
        )
    return real


def subprocess_preexec() -> None:
    """子进程 ``preexec_fn``：降低优先级并自成进程组，便于整组取消。"""
    try:
        os.nice(SUBPROCESS_NICE)
    except OSError:
        pass
    try:
        os.setsid()
    except OSError:
        pass


def human_size(nbytes: float) -> str:
    """把字节数格式化成中文界面友好的字符串。"""
    units = ("B", "KB", "MB", "GB", "TB", "PB")
    value = float(nbytes)
    for unit in units:
        if abs(value) < 1024.0 or unit == units[-1]:
            if unit == "B":
                return "%d B" % int(value)
            return "%.1f %s" % (value, unit)
        value /= 1024.0
    return "%.1f PB" % value
