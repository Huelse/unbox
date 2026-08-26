"""引擎抽象接口与通用解压驱动。

设计要点：**安全校验、冲突策略、进度统计、取消响应、炸弹监测这些逻辑只写一遍**，
放在 :meth:`ArchiveEngine.extract` 的默认实现里；各格式引擎只需要提供
「列条目」和「打开某个条目的字节流」两件事。走子进程的引擎（7zz / unrar）
如果批量解压明显更快，可以覆写 :meth:`extract` 走自己的路径，但仍然必须
在写盘前调用 :func:`unbox.security.validate_dest`。
"""

from __future__ import annotations

import os
import shutil
import threading
import time
from typing import BinaryIO, Callable, Dict, Iterable, List, NamedTuple, Optional, Sequence

from .. import security
from ..errors import Canceled, NotFound, SecurityError
from ..log import get as get_logger

log = get_logger("engine")

#: 写盘缓冲区，机械盘上 1MiB 比 64KiB 明显更快
CHUNK_SIZE = 1024 * 1024

#: 条目类型
KIND_FILE = "file"
KIND_DIR = "dir"
KIND_SYMLINK = "symlink"
KIND_SPECIAL = "special"


class Entry(NamedTuple):
    """压缩包内的一个条目（统一各引擎的差异）。"""

    #: 包内完整路径，始终以 ``/`` 分隔，已按选定编码解码
    name: str
    kind: str = KIND_FILE
    #: 解压后大小
    size: int = 0
    #: 压缩后占用
    packed_size: int = 0
    #: 修改时间（Unix 时间戳）
    mtime: Optional[int] = None
    #: 该条目是否加密
    encrypted: bool = False
    #: POSIX 权限位（不含文件类型）；未知时为 0
    mode: int = 0
    #: 符号链接的目标
    link_target: Optional[str] = None
    crc: Optional[int] = None

    @property
    def is_dir(self) -> bool:
        return self.kind == KIND_DIR

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "kind": self.kind,
            "is_dir": self.is_dir,
            "size": self.size,
            "packed_size": self.packed_size,
            "mtime": self.mtime,
            "encrypted": self.encrypted,
            "link_target": self.link_target,
        }


class ArchiveInfo(NamedTuple):
    """整个压缩包的元信息。"""

    format: str
    entry_count: int = 0
    total_size: int = 0
    total_packed: int = 0
    #: 固实包（7z solid / rar solid）：随机读取单个文件很慢，前端要提示
    solid: bool = False
    #: 是否存在加密条目
    encrypted: bool = False
    #: 头部加密：不给密码连目录都列不出来
    header_encrypted: bool = False
    encoding_detected: Optional[str] = None
    encoding_confidence: float = 1.0
    encoding_scores: Optional[Dict[str, float]] = None
    #: 分卷文件清单与缺失的卷
    volumes: Optional[List[str]] = None
    missing_volumes: Optional[List[str]] = None
    #: 引擎标识，便于排查问题
    engine: str = ""

    def to_dict(self) -> dict:
        return {
            "format": self.format,
            "entry_count": self.entry_count,
            "total_size": self.total_size,
            "total_packed": self.total_packed,
            "solid": self.solid,
            "encrypted": self.encrypted,
            "header_encrypted": self.header_encrypted,
            "encoding_detected": self.encoding_detected,
            "encoding_confidence": self.encoding_confidence,
            "encoding_scores": self.encoding_scores or {},
            "volumes": self.volumes or [],
            "missing_volumes": self.missing_volumes or [],
            "engine": self.engine,
        }


#: 同名冲突策略
CONFLICT_SKIP = "skip"
CONFLICT_OVERWRITE = "overwrite"
CONFLICT_RENAME = "rename"
CONFLICT_POLICIES = (CONFLICT_SKIP, CONFLICT_OVERWRITE, CONFLICT_RENAME)


class ExtractionContext:
    """一次解压任务的可变状态：进度、取消、警告、回滚清单。"""

    def __init__(
        self,
        dest: str,
        archive_size: int,
        conflict: str = CONFLICT_SKIP,
        cancel_event: Optional[threading.Event] = None,
        on_progress: Optional[Callable[["ExtractionContext"], None]] = None,
    ) -> None:
        self.dest = dest
        self.conflict = conflict if conflict in CONFLICT_POLICIES else CONFLICT_SKIP
        self.cancel_event = cancel_event or threading.Event()
        self.on_progress = on_progress

        self.bomb_guard = security.BombGuard(archive_size)
        self.warnings: List[str] = []
        #: 未通过安全校验、被拦下未写盘的条目数
        self.blocked = 0
        #: 本次任务写出的文件，用于取消/失败时回滚
        self.written_paths: List[str] = []
        self.created_dirs: List[str] = []

        self.total_bytes = 0
        self.done_bytes = 0
        self.total_files = 0
        self.done_files = 0
        self.current_entry: Optional[str] = None
        self._last_report = 0.0

    # -- 取消 ---------------------------------------------------------------

    @property
    def canceled(self) -> bool:
        return self.cancel_event.is_set()

    def check_canceled(self) -> None:
        if self.canceled:
            raise Canceled()

    # -- 进度 ---------------------------------------------------------------

    def advance(self, nbytes: int) -> None:
        self.done_bytes += nbytes
        self.bomb_guard.add(nbytes)
        self._maybe_report()

    def set_progress(self, ratio: float) -> None:
        """给只能拿到百分比的引擎（7zz -bsp1）用。"""
        if self.total_bytes:
            self.done_bytes = int(self.total_bytes * max(0.0, min(1.0, ratio)))
        self._maybe_report()

    def _maybe_report(self) -> None:
        if self.on_progress is None:
            return
        now = time.monotonic()
        # 每 0.4 秒最多回报一次，避免高频写库
        if now - self._last_report >= 0.4:
            self._last_report = now
            self.on_progress(self)

    def flush_progress(self) -> None:
        if self.on_progress is not None:
            self._last_report = time.monotonic()
            self.on_progress(self)

    @property
    def ratio(self) -> float:
        if self.total_bytes <= 0:
            return 1.0 if self.done_files >= self.total_files and self.total_files else 0.0
        return min(1.0, self.done_bytes / self.total_bytes)

    # -- 警告与回滚 ---------------------------------------------------------

    def warn(self, message: str) -> None:
        # 单个包里成千上万个链接条目时，警告列表本身会变成内存问题
        if len(self.warnings) < 200:
            self.warnings.append(message)
        elif len(self.warnings) == 200:
            self.warnings.append("……更多同类警告已省略")

    def rollback(self) -> None:
        """删除本次任务写出的内容。取消与失败都要走这里，不留半成品。"""
        for path in reversed(self.written_paths):
            try:
                os.unlink(path)
            except OSError:
                pass
        for path in reversed(self.created_dirs):
            try:
                os.rmdir(path)
            except OSError:
                pass  # 目录非空说明里面有用户原有文件，不能删
        self.written_paths.clear()
        self.created_dirs.clear()


class ExtractResult(NamedTuple):
    extracted_files: int
    extracted_bytes: int
    skipped: int
    warnings: List[str]
    #: 因未通过安全校验被拦下的条目数（路径穿越、链接、特殊文件）
    blocked: int = 0


class ArchiveEngine:
    """压缩包引擎抽象基类。"""

    #: 引擎标识，写进 ArchiveInfo.engine
    engine_id = "base"

    def __init__(self, path: str, caps, format_id: str) -> None:
        self.path = path
        self.caps = caps
        self.format_id = format_id
        try:
            self.archive_size = os.path.getsize(path)
        except OSError:
            self.archive_size = 0

    # -- 子类必须实现 -------------------------------------------------------

    def list_entries(self) -> List[Entry]:
        """返回包内**全部**条目的扁平列表。懒加载的分层由上层按前缀切片实现。"""
        raise NotImplementedError

    def info(self) -> ArchiveInfo:
        """返回压缩包元信息。"""
        raise NotImplementedError

    def open_entry(self, entry: Entry) -> BinaryIO:
        """打开某个条目的只读字节流，调用方负责关闭。"""
        raise NotImplementedError

    def close(self) -> None:
        """释放底层句柄。"""

    def __enter__(self) -> "ArchiveEngine":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    # -- 通用实现 -----------------------------------------------------------

    def find_entry(self, name: str) -> Entry:
        for entry in self.list_entries():
            if entry.name == name:
                return entry
        raise NotFound("压缩包内不存在该条目：%s" % name)

    def select(self, names: Optional[Sequence[str]]) -> List[Entry]:
        """按用户勾选的名字挑出要解压的条目。

        勾选一个目录等于勾选它下面的全部内容；``names`` 为 ``None`` 表示整包。
        """
        entries = self.list_entries()
        if not names:
            return entries

        wanted = set(names)
        prefixes = tuple(name.rstrip("/") + "/" for name in names)
        selected = [
            entry
            for entry in entries
            if entry.name in wanted or entry.name.startswith(prefixes)
        ]
        if not selected:
            raise NotFound("勾选的条目在压缩包中不存在")
        return selected

    def extract(self, entries: Sequence[Entry], ctx: ExtractionContext) -> ExtractResult:
        """通用解压驱动：逐条目走安全校验 → 冲突策略 → 流式写盘。"""
        files = [e for e in entries if e.kind == KIND_FILE]
        ctx.total_files = len(files)
        ctx.total_bytes = sum(e.size for e in files)

        security.check_free_space(ctx.dest, ctx.total_bytes)

        skipped = 0
        extracted = 0
        # 先建目录：空目录也要还原，且保证文件写入时父目录已存在
        for entry in entries:
            ctx.check_canceled()
            if entry.kind == KIND_DIR:
                safe_dir = self._safe_target(entry, ctx)
                if safe_dir is not None:
                    self._ensure_dir(safe_dir, ctx)

        for entry in entries:
            ctx.check_canceled()

            if entry.kind == KIND_DIR:
                continue
            if entry.kind in (KIND_SYMLINK, KIND_SPECIAL):
                ctx.warn("已跳过 %s（%s）" % (entry.name, "符号链接" if entry.kind == KIND_SYMLINK else "特殊文件"))
                ctx.blocked += 1
                skipped += 1
                continue

            target = self._safe_target(entry, ctx)
            if target is None:
                skipped += 1
                continue
            resolved = self._apply_conflict_policy(target, ctx)
            if resolved is None:
                ctx.warn("已跳过已存在的文件：%s" % entry.name)
                skipped += 1
                ctx.done_files += 1
                ctx.advance(entry.size)
                continue

            ctx.current_entry = entry.name
            self._ensure_dir(os.path.dirname(resolved), ctx)
            self._write_entry(entry, resolved, ctx)
            # 每个条目结束时再判定一次：单个超大文件可能一次都没跨过采样点
            ctx.bomb_guard.check()
            ctx.done_files += 1
            extracted += 1

        ctx.flush_progress()
        return ExtractResult(extracted, ctx.done_bytes, skipped, list(ctx.warnings), ctx.blocked)

    # -- 内部 ---------------------------------------------------------------

    def _safe_target(self, entry: Entry, ctx: ExtractionContext) -> Optional[str]:
        """安全校验一个条目的落盘路径；不合法则记警告并返回 ``None``。

        单个恶意条目**跳过**而不是让整个任务失败：一个几千文件的包里混进一条
        ``../x``，用户要的是「其余文件正常解出来 + 明确告诉我哪条被拦了」，
        而不是什么都拿不到。拦截数会单独回报，前端据此显示醒目提示。
        绝不放宽的是「未通过校验就不写盘」这条底线。
        """
        try:
            return security.validate_dest(entry.name, ctx.dest)
        except SecurityError as exc:
            log.warning("拦截不安全条目 %r：%s", entry.name, exc.message)
            ctx.warn(exc.message)
            ctx.blocked += 1
            return None

    def _ensure_dir(self, path: str, ctx: ExtractionContext) -> None:
        if not path or os.path.isdir(path):
            return
        # 逐层记录新建的目录，回滚时才能删干净（已存在的目录不能碰）
        missing: List[str] = []
        cursor = path
        while cursor and not os.path.isdir(cursor) and cursor.startswith(ctx.dest):
            missing.append(cursor)
            parent = os.path.dirname(cursor)
            if parent == cursor:
                break
            cursor = parent
        os.makedirs(path, mode=0o755, exist_ok=True)
        ctx.created_dirs.extend(reversed(missing))

    def _apply_conflict_policy(self, target: str, ctx: ExtractionContext) -> Optional[str]:
        """返回最终写入路径；``None`` 表示按策略跳过。"""
        if not os.path.lexists(target):
            return target
        if ctx.conflict == CONFLICT_SKIP:
            return None
        if ctx.conflict == CONFLICT_OVERWRITE:
            # 目标是目录时不能直接覆盖成文件，退化为跳过并警告
            if os.path.isdir(target) and not os.path.islink(target):
                ctx.warn("已跳过 %s：同名的是一个目录" % os.path.basename(target))
                return None
            return target

        stem, ext = os.path.splitext(target)
        for index in range(1, 10000):
            candidate = "%s (%d)%s" % (stem, index, ext)
            if not os.path.lexists(candidate):
                return candidate
        ctx.warn("已跳过 %s：重命名次数超出上限" % os.path.basename(target))
        return None

    def _write_entry(self, entry: Entry, target: str, ctx: ExtractionContext) -> None:
        """把一个条目流式写到磁盘。中途取消/出错时删掉半成品。"""
        temp = target + ".unbox-part"
        try:
            with self.open_entry(entry) as source, open(temp, "wb") as sink:
                while True:
                    ctx.check_canceled()
                    chunk = source.read(CHUNK_SIZE)
                    if not chunk:
                        break
                    sink.write(chunk)
                    ctx.advance(len(chunk))
            os.replace(temp, target)
            ctx.written_paths.append(target)
        except BaseException:
            try:
                os.unlink(temp)
            except OSError:
                pass
            raise

        if entry.mode:
            try:
                os.chmod(target, security.safe_file_mode(entry.mode))
            except OSError:
                pass
        if entry.mtime:
            try:
                os.utime(target, (entry.mtime, entry.mtime))
            except OSError:
                pass


def build_tree_level(entries: Iterable[Entry], inner: str) -> List[dict]:
    """从扁平条目列表切出某一层目录的内容（懒加载用）。

    压缩包里常常**不显式记录目录条目**（例如只写了 ``a/b/c.txt`` 而没有 ``a/`` 和
    ``a/b/``），所以中间目录要从文件路径里推导出来，否则界面上会出现点不进去的层级。
    显式目录条目与推导出来的目录节点在这里合并成一个。
    """
    prefix = (inner.strip("/") + "/") if inner.strip("/") else ""
    children: Dict[str, dict] = {}

    def dir_node(name: str) -> dict:
        node = children.get(name)
        if node is None or not node.get("is_dir"):
            node = {
                "name": name,
                "path": prefix + name,
                "kind": KIND_DIR,
                "is_dir": True,
                "size": 0,
                "packed_size": 0,
                "mtime": None,
                "encrypted": False,
                "link_target": None,
                "child_count": 0,
            }
            children[name] = node
        return node

    for entry in entries:
        name = entry.name.strip("/")
        if not name or not name.startswith(prefix):
            continue
        remainder = name[len(prefix):]
        if not remainder:
            continue

        head, _, tail = remainder.partition("/")
        if not head:
            continue

        if tail or entry.is_dir:
            # 中间目录，或该层上的一个显式目录条目
            node = dir_node(head)
            if tail:
                node["size"] += entry.size
                node["packed_size"] += entry.packed_size
                node["child_count"] += 1
                node["encrypted"] = node["encrypted"] or entry.encrypted
                if entry.mtime and (node["mtime"] is None or entry.mtime > node["mtime"]):
                    node["mtime"] = entry.mtime
            elif entry.mtime and node["mtime"] is None:
                node["mtime"] = entry.mtime
        else:
            node = entry.to_dict()
            node["path"] = prefix + head
            node["name"] = head
            children[head] = node

    result = list(children.values())
    result.sort(key=lambda item: (not item.get("is_dir"), item["name"].lower()))
    return result
