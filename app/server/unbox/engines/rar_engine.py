"""RAR 引擎（系统 ``unrar``）。

**默认不启用**：只有在自带的 7zz 缺失时才会被选中，理由见 `docs/TASKS.md` 的 D13ーー
自带 7zz 是随包分发的已知版本、rar5 支持完整、与其他格式共用同一条经过测试的代码路径；
而系统上的 ``unrar`` 版本未知，可能是完全不支持 rar5 的 ``unrar-free``，命令行也不兼容。

命令约定：

- 列目录：``unrar vt -- <path>``，输出为 ``  键: 值`` 的块，空行分隔；
- 单文件流式：``unrar p -inul -- <path> <entry>``（``-inul`` 关掉横幅，只留数据）；
- 解压：``unrar x -y -- <path> <staging>/``，同样走「暂存目录 + 校验后搬移」，
  绝不让 unrar 直接写用户目录；
- 密码：``-p<密码>``；**没有密码时必须传 ``-p-``**，否则遇到加密包会卡在交互提示上；
- 进度：unrar 没有稳定的机器可读进度，按「已搬移条目数 / 总条目数」估算（README §8）。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
import time
from typing import BinaryIO, Dict, List, Optional, Sequence

from .. import security
from ..errors import (
    ArchiveBroken,
    Canceled,
    EngineUnavailable,
    PasswordRequired,
    PasswordWrong,
    VolumeMissing,
)
from ..log import get as get_logger
from .base import (
    KIND_DIR,
    KIND_FILE,
    KIND_SPECIAL,
    KIND_SYMLINK,
    ArchiveEngine,
    ArchiveInfo,
    Entry,
    ExtractionContext,
    ExtractResult,
)
from .sevenzip_engine import (
    STAGING_PREFIX, _close_pipe, _collect, _mode_from_string, _terminate,
)

log = get_logger("engine.rar")

#: ``       Name: dir/file.txt``
_KV = re.compile(r"^\s*(?P<key>[A-Za-z][A-Za-z0-9 ]*?)\s*:\s(?P<value>.*)$")
_MTIME = re.compile(r"(\d{4})-(\d{2})-(\d{2})\s+(\d{2}):(\d{2}):(\d{2})")

_PASSWORD_MARKERS = (
    "password", "Password", "Corrupt header", "wrong password", "encrypted headers",
)
_VOLUME_MARKERS = ("volume", "Volume", "Cannot find volume")


class RarEngine(ArchiveEngine):
    """系统 unrar 子进程引擎。"""

    engine_id = "unrar"

    def __init__(self, path: str, caps, format_id: str, password: Optional[str] = None) -> None:
        super().__init__(path, caps, format_id)
        self.password = password
        self.binary = caps.unrar.path if caps.unrar.available else shutil.which("unrar")
        if not self.binary:
            raise EngineUnavailable("处理 RAR 需要 unrar 或 7zz 组件，但当前都不可用")
        self._entries: Optional[List[Entry]] = None
        self._solid = False
        self._volumes = 0

    def _password_args(self) -> List[str]:
        # -p- 表示「不使用密码」，不传的话遇到加密包会等待终端输入
        return ["-p%s" % self.password] if self.password else ["-p-"]

    def _run(self, args: Sequence[str], timeout: Optional[int] = None):
        try:
            return subprocess.run(
                [self.binary, *args],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout,
                check=False,
                preexec_fn=security.subprocess_preexec,
            )
        except subprocess.TimeoutExpired:
            raise ArchiveBroken("读取 RAR 超时，文件可能已损坏") from None
        except OSError as exc:
            raise EngineUnavailable("无法运行 unrar：%s" % exc) from None

    # -- 列目录 -------------------------------------------------------------

    def list_entries(self) -> List[Entry]:
        if self._entries is not None:
            return self._entries

        completed = self._run(
            ["vt", "-idc", *self._password_args(), "--", self.path],
            timeout=security.LIST_TIMEOUT,
        )
        stdout = completed.stdout.decode("utf-8", "replace")
        stderr = completed.stderr.decode("utf-8", "replace")

        if completed.returncode not in (0, 1):  # 1 = 有警告但可读
            combined = stderr + stdout
            if any(marker in combined for marker in _PASSWORD_MARKERS):
                raise (PasswordWrong() if self.password else PasswordRequired())
            if any(marker in combined for marker in _VOLUME_MARKERS):
                raise VolumeMissing("RAR 分卷不完整，请确认所有分卷都在同一目录")
            raise ArchiveBroken("unrar 读取失败：%s" % (stderr.strip() or "未知错误"))

        self._entries = self._parse(stdout)
        return self._entries

    def _parse(self, stdout: str) -> List[Entry]:
        entries: List[Entry] = []
        block: Dict[str, str] = {}

        def flush() -> None:
            nonlocal block
            if "Name" in block:
                entries.append(self._entry_from_block(block))
            elif "Volume" in block and block.get("Volume", "").isdigit():
                self._volumes = int(block["Volume"])
            block = {}

        for raw_line in stdout.splitlines():
            if not raw_line.strip():
                flush()
                continue
            match = _KV.match(raw_line)
            if match:
                block[match.group("key").strip()] = match.group("value").strip()
        flush()
        return entries

    def _entry_from_block(self, block: Dict[str, str]) -> Entry:
        name = block.get("Name", "").replace("\\", "/")
        type_field = block.get("Type", "File").lower()
        attributes = block.get("Attributes", "")
        flags = block.get("Flags", "")

        if "solid" in flags:
            self._solid = True

        if "directory" in type_field:
            kind = KIND_DIR
        elif "link" in type_field or attributes.startswith("l"):
            kind = KIND_SYMLINK
        elif attributes[:1] in ("c", "b", "p", "s"):
            kind = KIND_SPECIAL
        else:
            kind = KIND_FILE

        mode = 0
        if len(attributes) >= 10 and attributes[0] in "-dlcbps":
            mode = _mode_from_string(attributes[1:10])

        return Entry(
            name=name.rstrip("/") if kind == KIND_DIR else name,
            kind=kind,
            size=_int(block.get("Size", "")) if kind == KIND_FILE else 0,
            packed_size=_int(block.get("Packed size", "")),
            mtime=_mtime(block.get("mtime") or block.get("Mtime") or ""),
            encrypted="encrypted" in flags.lower(),
            mode=mode,
        )

    def info(self) -> ArchiveInfo:
        entries = self.list_entries()
        return ArchiveInfo(
            format=self.format_id,
            entry_count=len(entries),
            total_size=sum(e.size for e in entries),
            total_packed=self.archive_size,
            solid=self._solid,
            encrypted=any(e.encrypted for e in entries),
            header_encrypted=False,
            encoding_detected="utf-8",  # RAR 头里的文件名是 UTF-16/UTF-8
            encoding_confidence=1.0,
            volumes=None,
            engine=self.engine_id,
        )

    # -- 读取 ---------------------------------------------------------------

    def open_entry(self, entry: Entry) -> BinaryIO:
        argv = [self.binary, "p", "-inul", *self._password_args(), "--", self.path, entry.name]
        try:
            process = subprocess.Popen(
                argv,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                preexec_fn=security.subprocess_preexec,
            )
        except OSError as exc:
            raise EngineUnavailable("无法运行 unrar：%s" % exc) from None
        return _UnrarStream(process, entry.name)  # type: ignore[return-value]

    def verify_password(self, password: str) -> bool:
        previous = self.password
        self.password = password
        try:
            self._entries = None
            entries = [e for e in self.list_entries() if e.kind == KIND_FILE]
            target = next((e for e in entries if e.encrypted), None) or (
                entries[0] if entries else None
            )
            if target is None:
                return True
            with self.open_entry(target) as stream:
                stream.read(1)
            return True
        except (PasswordWrong, PasswordRequired, ArchiveBroken):
            return False
        finally:
            self.password = previous
            self._entries = None

    # -- 解压 ---------------------------------------------------------------

    def extract(self, entries: Sequence[Entry], ctx: ExtractionContext) -> ExtractResult:
        """与 7zz 引擎同构：解到目标目录内的暂存区，逐个校验后搬移。"""
        candidates: List[Entry] = []
        for entry in entries:
            if entry.kind in (KIND_SYMLINK, KIND_SPECIAL):
                ctx.warn("已跳过 %s（%s）" % (
                    entry.name, "符号链接" if entry.kind == KIND_SYMLINK else "特殊文件"))
                ctx.blocked += 1
                continue
            try:
                security.sanitize_entry_name(entry.name)
            except security.SecurityError as exc:
                ctx.warn(exc.message)
                ctx.blocked += 1
                continue
            candidates.append(entry)

        files = [e for e in candidates if e.kind == KIND_FILE]
        ctx.total_files = len(files)
        ctx.total_bytes = sum(e.size for e in files)
        security.check_free_space(ctx.dest, ctx.total_bytes)

        if not candidates:
            ctx.flush_progress()
            return ExtractResult(0, 0, ctx.blocked, list(ctx.warnings), ctx.blocked)

        staging = os.path.join(ctx.dest, "%s%d" % (STAGING_PREFIX, os.getpid()))
        try:
            os.makedirs(staging, mode=0o700, exist_ok=True)
            self._run_extract(staging, candidates, ctx)
            # 搬移逻辑与 7zz 引擎完全一致，直接复用
            from .sevenzip_engine import SevenZipEngine

            skipped = SevenZipEngine._move_into_place(self, staging, ctx)  # type: ignore[arg-type]
        finally:
            shutil.rmtree(staging, ignore_errors=True)

        ctx.flush_progress()
        return ExtractResult(
            ctx.done_files, ctx.done_bytes, skipped + ctx.blocked, list(ctx.warnings), ctx.blocked
        )

    def _run_extract(
        self, staging: str, candidates: Sequence[Entry], ctx: ExtractionContext
    ) -> None:
        args = [self.binary, "x", "-y", "-idc", *self._password_args(), "--", self.path]
        # 逐条目列出会撑爆命令行长度；全量解压时不加条目，靠搬移阶段筛
        if len(candidates) < len(self.list_entries()) and len(candidates) <= 200:
            args.extend(entry.name for entry in candidates)
        args.append(staging + os.sep)

        try:
            process = subprocess.Popen(
                args,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                preexec_fn=security.subprocess_preexec,
            )
        except OSError as exc:
            raise EngineUnavailable("无法运行 unrar：%s" % exc) from None

        stderr_tail: List[str] = []
        thread = threading.Thread(target=_collect, args=(process.stderr, stderr_tail), daemon=True)
        thread.start()

        try:
            while process.poll() is None:
                if ctx.canceled:
                    _terminate(process)
                    raise Canceled()
                time.sleep(0.2)
        finally:
            thread.join(timeout=1)
            _close_pipe(process.stderr)

        if process.returncode not in (0, 1):
            message = "\n".join(stderr_tail)
            if any(marker in message for marker in _PASSWORD_MARKERS):
                raise PasswordWrong("密码不正确，或该压缩包需要密码")
            if any(marker in message for marker in _VOLUME_MARKERS):
                raise VolumeMissing("RAR 分卷不完整，请确认所有分卷都在同一目录")
            raise ArchiveBroken("unrar 解压失败：%s" % (message.strip() or "未知错误"))


class _UnrarStream:
    """把 ``unrar p`` 的 stdout 包装成文件对象，语义与 7zz 版一致。"""

    def __init__(self, process: subprocess.Popen, entry_name: str) -> None:
        self._process = process
        self._entry = entry_name
        self._eof = False
        self._stderr_tail: List[str] = []
        self._reader = threading.Thread(
            target=_collect, args=(process.stderr, self._stderr_tail), daemon=True
        )
        self._reader.start()

    def read(self, size: int = -1) -> bytes:
        assert self._process.stdout is not None
        chunk = self._process.stdout.read(size)
        if not chunk:
            self._eof = True
        return chunk

    def close(self) -> None:
        still_running = self._process.poll() is None
        _close_pipe(self._process.stdout)
        if still_running:
            _terminate(self._process)
        try:
            self._process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self._process.kill()
            self._process.wait(timeout=5)
        self._reader.join(timeout=1)
        _close_pipe(self._process.stderr)

        message = " ".join(self._stderr_tail)
        if any(marker in message for marker in _PASSWORD_MARKERS):
            raise PasswordWrong("密码不正确，或该压缩包需要密码")
        if any(marker in message for marker in _VOLUME_MARKERS):
            raise VolumeMissing("RAR 分卷不完整，请确认所有分卷都在同一目录")
        if self._eof and self._process.returncode not in (0, 1, None):
            raise ArchiveBroken(
                "读取 RAR 条目失败：%s" % (message.strip() or "未知错误"),
                detail={"entry": self._entry},
            )

    def __enter__(self) -> "_UnrarStream":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()


def _int(value: str) -> int:
    value = (value or "").replace(",", "").strip()
    try:
        return int(value)
    except ValueError:
        return 0


def _mtime(value: str) -> Optional[int]:
    match = _MTIME.search(value or "")
    if not match:
        return None
    try:
        return int(time.mktime((
            int(match.group(1)), int(match.group(2)), int(match.group(3)),
            int(match.group(4)), int(match.group(5)), int(match.group(6)), 0, 0, -1,
        )))
    except (ValueError, OverflowError):
        return None
