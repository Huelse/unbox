"""7zz 引擎（自带的官方 7-Zip Linux 静态二进制）。

承担 7z / iso / cab / wim / rpm / deb / 分卷 / AES 加密 zip 等标准库处理不了的格式。

## 安全上的关键设计

7zz 是自己写盘的，如果直接 `7zz x -o<目标目录>`，写盘路径就完全绕过了
:mod:`unbox.security`——这违反「所有写盘必须过安全校验层」的硬性规则。因此这里采用
**暂存目录 + 校验后搬移**：

1. 先列目录，把**未通过 :func:`~unbox.security.sanitize_entry_name` 的条目名剔除**，
   用 `-i@列表文件` 明确告诉 7zz 只解这些条目（配合 `-spd` 关闭通配符匹配，
   避免文件名里的 ``[`` ``*`` 被当成模式）；
2. 解到目标目录内部的私有暂存目录 ``.unbox-staging-<任务号>``——放在目标目录内
   是为了保证同卷，搬移才是 `rename` 而不是跨设备复制；
3. 遍历暂存目录，逐个文件过 :func:`~unbox.security.validate_dest` 再搬到最终位置，
   符号链接与特殊文件一律跳过；
4. `finally` 里清理暂存目录，取消与失败都不留半成品。

## 子进程约定

- 列目录：``7zz l -slt -sccUTF-8 -- <path>``，解析空行分隔的 ``Key = Value`` 块；
- 单文件流式：``7zz x -so``，管道直出，不落盘；
- 解压进度：``-bsp1`` 把百分比写到 stdout（用 ``\\r`` 与退格刷新），解析 ``NN%``；
- 密码：``-p<密码>``。密码会出现在进程列表里——NAS 是单用户信任域，这一点可接受
  （README §4 同此判断）；不给密码时必须传 ``-p`` 空参数，否则 7zz 会卡在交互提示上。
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import threading
import time
import uuid
from typing import BinaryIO, Dict, List, Optional, Sequence, Tuple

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

log = get_logger("engine.7z")

#: 解析 `-slt` 输出的 `Key = Value`
_KV = re.compile(r"^(?P<key>[A-Za-z][A-Za-z0-9 ]*?)\s*=\s?(?P<value>.*)$")
#: `-bsp1` 的百分比
_PERCENT = re.compile(r"(\d{1,3})%")
#: `Modified = 2026-08-26 09:11:27.6695960`
_MTIME = re.compile(r"^(\d{4})-(\d{2})-(\d{2})\s+(\d{2}):(\d{2}):(\d{2})")

#: 7zz 报「密码错误 / 需要密码」的特征串
_PASSWORD_MARKERS = ("Wrong password", "wrong password", "Cannot open encrypted archive")
#: 缺少分卷的特征串
_VOLUME_MARKERS = ("Unexpected end of archive", "Missing volume", "cannot find volume")

#: 暂存目录前缀
STAGING_PREFIX = ".unbox-staging-"


def new_staging_dir(dest: str) -> str:
    """为一次解压分配唯一的暂存目录。

    放在**目标目录内部**是为了保证同卷——搬移才是 `rename` 而不是跨设备复制。
    名字必须每次唯一：worker 数 ≥ 2 时，两个任务解压到同一个目标目录会共用
    以 pid 命名的暂存区，互相搬走对方的文件。
    """
    return os.path.join(dest, "%s%s" % (STAGING_PREFIX, uuid.uuid4().hex[:12]))


def find_7z() -> Optional[str]:
    """定位 7zz：优先自带二进制，其次系统安装。"""
    from ..capabilities import find_7z as _find

    return _find()


class _ProcessStream:
    """把 ``7zz x -so`` 的 stdout 包装成文件对象。

    关闭时检查退出码，把「密码错误」「包损坏」翻译成对应的业务异常——
    否则调用方只会看到一个静默截断的空流。
    """

    def __init__(self, process: subprocess.Popen, entry_name: str) -> None:
        self._process = process
        self._entry = entry_name
        self._eof = False
        self._stderr_tail: List[str] = []
        self._reader = threading.Thread(target=self._drain_stderr, daemon=True)
        self._reader.start()

    def _drain_stderr(self) -> None:
        assert self._process.stderr is not None
        for line in self._process.stderr:
            text = line.decode("utf-8", "replace").strip()
            if text and len(self._stderr_tail) < 40:
                self._stderr_tail.append(text)

    def read(self, size: int = -1) -> bytes:
        assert self._process.stdout is not None
        chunk = self._process.stdout.read(size)
        if not chunk:
            self._eof = True
        return chunk

    def close(self) -> None:
        still_running = self._process.poll() is None
        # 管道**始终**要关：只在进程还活着时关会漏 fd，长期运行的服务里
        # 预览几千个文件就会把 fd 用光。
        _close_pipe(self._process.stdout)
        if still_running:
            self._process.terminate()
        try:
            self._process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self._process.kill()
            self._process.wait(timeout=5)
        self._reader.join(timeout=1)
        _close_pipe(self._process.stderr)

        message = " ".join(self._stderr_tail)
        # 密码错误与缺卷任何时候都要暴露：调用方可能只读了几个字节就关流
        # （比如 verify_password），但这类错误在解密第一个块时就已经发生了。
        if any(marker in message for marker in _PASSWORD_MARKERS):
            raise PasswordWrong("密码不正确，或该压缩包需要密码")
        if any(marker in message for marker in _VOLUME_MARKERS):
            raise VolumeMissing("压缩包不完整：可能缺少分卷文件，请确认所有分卷都在同一目录")
        # 其余退出码只在「完整读完」时才有意义：提前关流会让 7zz 收到 SIGPIPE
        # 而以非零码退出，那不是错误。
        if self._eof and self._process.returncode not in (0, None):
            _raise_for_stderr(message, self._entry)

    def __enter__(self) -> "_ProcessStream":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()


def _raise_for_stderr(message: str, context: str = "") -> None:
    """把 7zz 的英文错误翻译成带中文文案的业务异常。"""
    if any(marker in message for marker in _PASSWORD_MARKERS):
        raise PasswordWrong("密码不正确，或该压缩包需要密码")
    if any(marker in message for marker in _VOLUME_MARKERS):
        raise VolumeMissing("压缩包不完整：可能缺少分卷文件，请确认所有分卷都在同一目录")
    detail = (": %s" % message.strip()) if message.strip() else ""
    raise ArchiveBroken("7zz 处理失败%s" % detail, detail={"entry": context} if context else None)


def _parse_attributes(value: str) -> Tuple[str, int]:
    """解析 ``Attributes = A lrwxrwxrwx`` -> ``(kind, mode)``。

    第一段是 DOS 属性（``D`` 表示目录），第二段（若有）是 POSIX 模式串，
    首字符 ``l``/``c``/``b``/``p``/``s`` 分别代表链接、字符设备、块设备、管道、套接字。
    """
    parts = value.split()
    kind = KIND_FILE
    mode = 0
    if parts and "D" in parts[0]:
        kind = KIND_DIR

    for part in parts[1:]:
        if len(part) >= 10 and part[0] in "-dlcbps":
            first = part[0]
            if first == "l":
                kind = KIND_SYMLINK
            elif first == "d":
                kind = KIND_DIR
            elif first in "cbps":
                kind = KIND_SPECIAL
            mode = _mode_from_string(part[1:10])
            break
    return kind, mode


def _mode_from_string(text: str) -> int:
    """``rwxr-xr-x`` -> ``0o755``"""
    if len(text) < 9:
        return 0
    mode = 0
    for index, char in enumerate(text[:9]):
        if char not in ("-", "S", "T"):
            mode |= 1 << (8 - index)
    return mode


def _parse_mtime(value: str) -> Optional[int]:
    match = _MTIME.match(value.strip())
    if not match:
        return None
    try:
        return int(time.mktime((
            int(match.group(1)), int(match.group(2)), int(match.group(3)),
            int(match.group(4)), int(match.group(5)), int(match.group(6)),
            0, 0, -1,
        )))
    except (ValueError, OverflowError):
        return None


def _parse_int(value: str) -> int:
    value = value.strip()
    if not value:
        return 0
    try:
        return int(value)
    except ValueError:
        return 0


class SevenZipEngine(ArchiveEngine):
    """自带 7zz 子进程引擎。"""

    engine_id = "7zz"

    def __init__(self, path: str, caps, format_id: str, password: Optional[str] = None) -> None:
        super().__init__(path, caps, format_id)
        self.password = password
        self.binary = find_7z()
        if not self.binary:
            raise EngineUnavailable("处理该格式需要 7zz 组件，但当前不可用")
        self._entries: Optional[List[Entry]] = None
        self._archive_props: Dict[str, str] = {}
        self._volume_props: Dict[str, str] = {}

    # -- 子进程 -------------------------------------------------------------

    def _password_args(self) -> List[str]:
        # 不带 -p 时 7zz 遇到加密包会等待终端输入，在无 tty 的服务里就是永久卡死
        return ["-p%s" % self.password] if self.password else ["-p"]

    def _run(self, args: Sequence[str], timeout: Optional[int] = None) -> subprocess.CompletedProcess:
        argv = [self.binary, *args]
        try:
            return subprocess.run(
                argv,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout,
                check=False,
                preexec_fn=security.subprocess_preexec,
            )
        except subprocess.TimeoutExpired:
            raise ArchiveBroken("读取压缩包超时（超过 %d 秒），文件可能已损坏" % (timeout or 0)) from None
        except OSError as exc:
            raise EngineUnavailable("无法运行 7zz：%s" % exc) from None

    # -- 列目录 -------------------------------------------------------------

    def list_entries(self) -> List[Entry]:
        if self._entries is not None:
            return self._entries

        completed = self._run(
            ["l", "-slt", "-sccUTF-8", *self._password_args(), "--", self.path],
            timeout=security.LIST_TIMEOUT,
        )
        stdout = completed.stdout.decode("utf-8", "replace")
        stderr = completed.stderr.decode("utf-8", "replace")

        if completed.returncode != 0:
            combined = stderr + stdout
            if any(marker in combined for marker in _PASSWORD_MARKERS):
                # 头部加密：不给密码连目录都列不出来
                raise (PasswordWrong() if self.password else PasswordRequired())
            _raise_for_stderr(combined)

        self._entries = self._parse_listing(stdout)
        return self._entries

    def _parse_listing(self, stdout: str) -> List[Entry]:
        """解析 ``-slt`` 输出。

        输出分三段：横幅 → 压缩包属性 → 条目列表，用纯短横线的行分隔。
        ``----------``（10 个）之后是条目；较短的短横线行分隔压缩包属性块。
        分卷包会出现多个属性块——外层 ``Type = Split`` 记录 ``Volumes``，
        内层才是真正的档案，因此外层单独留存、内层写入 ``_archive_props``。

        注意不能用 ``-ba``：它虽然去掉了横幅，但连同分隔线和压缩包属性块一起去掉了，
        ``Solid`` / ``Volumes`` 这些信息就拿不到了。横幅行不含 ``=`` 或以数字开头，
        不会被 ``_KV`` 误匹配，交给 ``header`` 段丢弃即可。
        """
        entries: List[Entry] = []
        block: Dict[str, str] = {}
        section = "header"

        def flush() -> None:
            nonlocal block
            if not block:
                return
            if section == "archive":
                if block.get("Type") == "Split":
                    self._volume_props = dict(block)
                else:
                    self._archive_props = dict(block)
            elif section == "entries" and "Path" in block:
                entries.append(self._entry_from_block(block))
            block = {}

        for raw_line in stdout.splitlines():
            line = raw_line.rstrip("\r")
            stripped = line.strip()
            if stripped and set(stripped) == {"-"}:
                flush()
                section = "entries" if len(stripped) >= 10 else "archive"
                continue
            if not stripped:
                flush()
                continue

            match = _KV.match(line)
            if match:
                block[match.group("key").strip()] = match.group("value")
        flush()

        return entries

    def _entry_from_block(self, block: Dict[str, str]) -> Entry:
        name = block.get("Path", "").replace("\\", "/")
        kind, mode = _parse_attributes(block.get("Attributes", ""))
        # 分卷包的外层「条目」就是内层档案本身，没有 Attributes，按文件处理
        size = _parse_int(block.get("Size", ""))
        return Entry(
            name=name.rstrip("/") if kind == KIND_DIR else name,
            kind=kind,
            size=0 if kind == KIND_DIR else size,
            packed_size=_parse_int(block.get("Packed Size", "")),
            mtime=_parse_mtime(block.get("Modified", "")),
            encrypted=block.get("Encrypted", "-").strip() == "+",
            mode=mode,
            crc=None,
        )

    def info(self) -> ArchiveInfo:
        entries = self.list_entries()
        props = self._archive_props
        volumes = _parse_int(self._volume_props.get("Volumes", "")) if self._volume_props else 0
        return ArchiveInfo(
            format=self.format_id,
            entry_count=len(entries),
            total_size=sum(e.size for e in entries),
            total_packed=self.archive_size,
            solid=props.get("Solid", "-").strip() == "+",
            encrypted=any(e.encrypted for e in entries) or "7zAES" in props.get("Method", ""),
            header_encrypted=False,  # 能列出来就说明头没加密（加密时上面已抛异常）
            encoding_detected="utf-8",  # 7z 的文件名一律 UTF-16 存储
            encoding_confidence=1.0,
            volumes=self._volume_names(volumes) if volumes else None,
            engine=self.engine_id,
        )

    def _volume_names(self, count: int) -> List[str]:
        """按 ``.001`` 命名规则推出全部分卷名，便于界面提示缺哪一卷。"""
        base, _, suffix = self.path.rpartition(".")
        if not suffix.isdigit():
            return []
        width = len(suffix)
        return ["%s.%s" % (os.path.basename(base), str(i).zfill(width)) for i in range(1, count + 1)]

    # -- 读取 ---------------------------------------------------------------

    def open_entry(self, entry: Entry) -> BinaryIO:
        argv = [
            self.binary, "x", "-so", "-bso0", "-bse2", "-y", "-spd",
            *self._password_args(), "--", self.path, entry.name,
        ]
        try:
            process = subprocess.Popen(
                argv,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                preexec_fn=security.subprocess_preexec,
            )
        except OSError as exc:
            raise EngineUnavailable("无法运行 7zz：%s" % exc) from None
        return _ProcessStream(process, entry.name)  # type: ignore[return-value]

    def verify_password(self, password: str) -> bool:
        """用给定密码试读第一个加密条目。"""
        previous = self.password
        self.password = password
        try:
            self._entries = None  # 头部加密时条目表本身就依赖密码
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
        """批量解压：先解到目标目录内的暂存区，再逐个校验后搬移。

        没有走基类的「逐条目 ``-so``」实现，是因为 7z 多为固实压缩：取第 N 个文件
        要先解开它前面的全部内容，逐条目取会退化成 O(n²)，几百个文件就不可用了。
        """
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
                log.warning("拦截不安全条目 %r：%s", entry.name, exc.message)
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

        staging = new_staging_dir(ctx.dest)
        list_file = None
        try:
            os.makedirs(staging, mode=0o700, exist_ok=True)
            # 全量解压时不传包含列表，让 7zz 一次过；部分解压才写列表文件
            selecting = len(candidates) < len(self.list_entries())
            if selecting:
                list_file = os.path.join(staging, ".unbox-include")
                with open(list_file, "w", encoding="utf-8") as handle:
                    handle.write("\n".join(entry.name for entry in candidates))

            self._run_extract(staging, list_file, ctx)
            skipped = self._move_into_place(staging, ctx)
        finally:
            shutil.rmtree(staging, ignore_errors=True)

        ctx.flush_progress()
        return ExtractResult(
            ctx.done_files, ctx.done_bytes, skipped + ctx.blocked, list(ctx.warnings), ctx.blocked
        )

    def _run_extract(self, staging: str, list_file: Optional[str], ctx: ExtractionContext) -> None:
        args = [
            self.binary, "x", "-bsp1", "-bso0", "-bse2", "-y", "-spd",
            "-scsUTF-8", "-o%s" % staging, *self._password_args(),
        ]
        if list_file:
            args.append("-i@%s" % list_file)
        args.extend(["--", self.path])

        try:
            process = subprocess.Popen(
                args,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                preexec_fn=security.subprocess_preexec,
            )
        except OSError as exc:
            raise EngineUnavailable("无法运行 7zz：%s" % exc) from None

        stderr_tail: List[str] = []
        stderr_thread = threading.Thread(
            target=_collect, args=(process.stderr, stderr_tail), daemon=True
        )
        stderr_thread.start()

        try:
            self._pump_progress(process, ctx)
        except Canceled:
            _terminate(process)
            raise
        finally:
            stderr_thread.join(timeout=1)
            _close_pipe(process.stdout)
            _close_pipe(process.stderr)

        if process.returncode != 0:
            _raise_for_stderr("\n".join(stderr_tail))

    def _pump_progress(self, process: subprocess.Popen, ctx: ExtractionContext) -> None:
        """读 ``-bsp1`` 的百分比。输出用 ``\\r`` 和退格刷新，按这两个字符切块。"""
        assert process.stdout is not None
        buffer = b""
        while True:
            if ctx.canceled:
                raise Canceled()
            chunk = process.stdout.read(256)
            if not chunk:
                break
            buffer += chunk
            # 只保留最后一段，百分比是单调递增的，丢掉中间态没有影响
            text = buffer.decode("utf-8", "replace").replace("\b", "\r")
            matches = _PERCENT.findall(text)
            if matches:
                # 7zz 阶段占总进度的 92%，剩下 8% 留给搬移阶段
                ctx.set_progress(min(1.0, int(matches[-1]) / 100.0) * 0.92)
            buffer = buffer[-256:]
        process.wait()

    def _move_into_place(self, staging: str, ctx: ExtractionContext) -> int:
        """遍历暂存目录，逐个文件过安全校验后搬到最终位置。"""
        skipped = 0
        staging_real = os.path.realpath(staging)

        for root, dirs, files in os.walk(staging, topdown=True):
            # 不跟随目录软链，防止 7zz 万一还原出链接把遍历带出暂存区
            dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(root, d))]
            for name in files:
                ctx.check_canceled()
                source = os.path.join(root, name)
                relative = os.path.relpath(source, staging)
                if relative.startswith(".unbox-include"):
                    continue

                if os.path.islink(source) or not os.path.isfile(source):
                    ctx.warn("已跳过 %s（符号链接或特殊文件）" % relative)
                    ctx.blocked += 1
                    continue
                if not os.path.realpath(source).startswith(staging_real + os.sep):
                    ctx.warn("已跳过 %s（解压结果逃出了暂存目录）" % relative)
                    ctx.blocked += 1
                    continue

                try:
                    target = security.validate_dest(relative, ctx.dest)
                except security.SecurityError as exc:
                    ctx.warn(exc.message)
                    ctx.blocked += 1
                    continue

                resolved = self._apply_conflict_policy(target, ctx)
                if resolved is None:
                    ctx.warn("已跳过已存在的文件：%s" % relative)
                    skipped += 1
                    continue

                self._ensure_dir(os.path.dirname(resolved), ctx)
                size = os.path.getsize(source)
                os.replace(source, resolved)
                try:
                    os.chmod(resolved, security.safe_file_mode(os.stat(resolved).st_mode))
                except OSError:
                    pass
                ctx.written_paths.append(resolved)
                ctx.done_files += 1
                ctx.done_bytes += size
                ctx.bomb_guard.add(size)
                ctx.current_entry = relative
                ctx._maybe_report()

        # 空目录也要还原
        for root, dirs, _ in os.walk(staging):
            for name in dirs:
                relative = os.path.relpath(os.path.join(root, name), staging)
                try:
                    self._ensure_dir(security.validate_dest(relative, ctx.dest), ctx)
                except security.SecurityError:
                    pass
        return skipped


def _close_pipe(stream) -> None:
    """安静地关掉一个子进程管道。"""
    if stream is None:
        return
    try:
        stream.close()
    except OSError:
        pass


def _collect(stream, sink: List[str]) -> None:
    if stream is None:
        return
    for line in stream:
        text = line.decode("utf-8", "replace").strip()
        if text and len(sink) < 40:
            sink.append(text)


def _terminate(process: subprocess.Popen) -> None:
    """取消时先礼后兵；子进程自成进程组，整组一起收掉。"""
    if process.poll() is not None:
        return
    try:
        os.killpg(os.getpgid(process.pid), 15)
    except OSError:
        process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(process.pid), 9)
        except OSError:
            process.kill()
