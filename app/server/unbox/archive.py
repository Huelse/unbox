"""压缩包服务层：打开、列目录（带缓存）、密码校验。

把「授权校验 → 选引擎 → 取密码 → 列条目 → 缓存」这条链路收在一处，
HTTP 层（:mod:`unbox.api`）与任务层（:mod:`unbox.tasks`）都从这里取引擎，
避免两边各写一份授权检查。
"""

from __future__ import annotations

import hashlib
import os
import shutil
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import (
    access, cache as cache_module, encoding as encoding_module, formats, paths, security,
)
from .auth import GatewayUser
from .engines import ArchiveEngine, open_archive
from .engines.base import Entry, build_tree_level
from .errors import BadRequest, NotFound, PasswordRequired, PasswordWrong, UnsupportedFormat
from .log import get as get_logger

log = get_logger("archive")


def resolve_archive(user: GatewayUser, path: str) -> str:
    """校验压缩包路径：必须已授权、存在、是普通文件。"""
    real = access.resolve_read_path(user, path)
    if not os.path.exists(real):
        raise NotFound("文件不存在：%s" % path)
    if not os.path.isfile(real):
        raise BadRequest("该路径不是文件：%s" % path)
    access.ensure_readable(user, real)
    return real


def detect_format(real_path: str) -> str:
    format_id = formats.detect(real_path)
    if not format_id:
        raise UnsupportedFormat("无法识别该文件的压缩格式")
    return format_id


def open_engine(
    app,
    user: GatewayUser,
    path: str,
    encoding: Optional[str] = None,
    password_token: Optional[str] = None,
    password: Optional[str] = None,
    chain: Optional[Sequence[str]] = None,
) -> Tuple[ArchiveEngine, str]:
    """打开压缩包，返回 ``(引擎, 实际读取的文件路径)``。调用方负责 ``close()``。

    ``chain`` 非空时表示要打开的是嵌套在里面的压缩包，先逐层物化到临时文件。
    """
    outer_real = resolve_archive(user, path)
    if chain:
        real = _materialize(app, user, path, outer_real, chain, encoding, password_token)
        # 内层包不再套用外层的密码与编码：它是另一个独立的压缩包
        password, password_token, encoding = None, None, None
    else:
        real = outer_real
    format_id = detect_format(real)

    if password is None and password_token:
        password = app.sessions.resolve(user.uid, real, password_token)

    engine = open_archive(
        real, app.capabilities, format_id, password=password, encoding=encoding
    )

    # 标准库处理不了 AES 加密的 zip，检出后自动切到 7zz（README §4）
    if format_id == "zip" and hasattr(engine, "needs_sevenzip"):
        try:
            needs = engine.needs_sevenzip()
        except Exception:  # noqa: BLE001 - 探测失败按不需要处理，让后续报真正的错
            needs = False
        if needs:
            engine.close()
            log.info("检出 AES 加密的 zip，切换到 7zz 引擎：%s", os.path.basename(real))
            engine = open_archive(
                real, app.capabilities, "7z", password=password, encoding=encoding
            )
    return engine, real


def _cache_key(
    real_path: str, encoding: Optional[str], chain: Optional[Sequence[str]] = None
) -> Optional[str]:
    """索引缓存键：文件指纹 + 选定编码 +（嵌套时）内层链。

    编码必须进键——换编码等于换一套文件名；嵌套链也必须进键，否则内外层会互相覆盖。
    """
    fingerprint = cache_module.fingerprint(real_path)
    if fingerprint is None:
        return None
    suffix = ("|" + "|".join(chain)) if chain else ""
    return "%s:%s%s" % (fingerprint, encoding or "auto", suffix)


def load_index(
    app,
    user: GatewayUser,
    path: str,
    encoding: Optional[str] = None,
    password_token: Optional[str] = None,
    refresh: bool = False,
    chain: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """取得压缩包的完整索引（``{"info": ..., "entries": [...]}``），优先走缓存。"""
    real = resolve_archive(user, path)

    # 用到密码的压缩包**完全不走缓存**：缓存按文件指纹作键，与用户无关，
    # 一旦把「解密后的目录树」写进去，另一个没有密码的用户就能直接读到它。
    password = app.sessions.resolve(user.uid, real, password_token) if password_token else None
    key = None if password else _cache_key(real, encoding, chain)

    if key and not refresh:
        cached = app.cache.get(key)
        if cached is not None:
            return cached

    engine, _ = open_engine(
        app, user, path, encoding=encoding, password=password,
        password_token=password_token, chain=chain,
    )
    try:
        entries = engine.list_entries()
        info = engine.info()
    finally:
        engine.close()

    index = {
        "info": info.to_dict(),
        "entries": [entry.to_dict() for entry in entries],
    }
    if key:
        app.cache.put(key, index)
    return index


def _entries_from_index(index: Dict[str, Any]) -> List[Entry]:
    return [
        Entry(
            name=item["name"],
            kind=item.get("kind", "file"),
            size=item.get("size", 0),
            packed_size=item.get("packed_size", 0),
            mtime=item.get("mtime"),
            encrypted=item.get("encrypted", False),
            link_target=item.get("link_target"),
        )
        for item in index.get("entries", [])
    ]


def list_level(
    app,
    user: GatewayUser,
    path: str,
    inner: str = "",
    encoding: Optional[str] = None,
    password_token: Optional[str] = None,
    refresh: bool = False,
    chain: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """列出压缩包内某一层目录（懒加载）。``chain`` 非空时列的是嵌套在里面的压缩包。"""
    chain = list(chain or [])
    security.check_nest_depth(len(chain))
    index = load_index(
        app, user, path, encoding=encoding, password_token=password_token,
        refresh=refresh, chain=chain,
    )
    entries = _entries_from_index(index)
    inner = (inner or "").strip("/")

    level = build_tree_level(entries, inner)
    if inner and not level and not any(e.name == inner for e in entries):
        raise NotFound("压缩包内不存在该目录：%s" % inner)

    info = dict(index["info"])
    info["encoding_candidates"] = encoding_module.candidate_list()
    # 标出哪些条目本身也是压缩包，前端据此显示「可以点进去」
    for item in level:
        item["is_archive"] = (not item.get("is_dir")) and bool(
            formats.from_extension(item.get("name", ""))
        )
    return {
        "path": path,
        "inner": inner,
        "chain": chain,
        "nest_depth": len(chain),
        "nest_depth_limit": security.MAX_NEST_DEPTH,
        "parent": inner.rsplit("/", 1)[0] if "/" in inner else ("" if inner else None),
        "entries": level,
        "info": info,
    }


def verify_password(app, user: GatewayUser, path: str, password: str) -> str:
    """校验密码并签发会话 token。密码本身只留在内存里。"""
    if not password:
        raise BadRequest("密码不能为空")

    real = resolve_archive(user, path)
    engine, _ = open_engine(app, user, path, password=password)
    try:
        verifier = getattr(engine, "verify_password", None)
        if verifier is None:
            raise UnsupportedFormat("该格式不支持密码校验")
        if not verifier(password):
            raise PasswordWrong()
    finally:
        engine.close()

    return app.sessions.issue(user.uid, real, password)


def require_password_state(info: Dict[str, Any], has_password: bool) -> None:
    """加密包但没给密码时，抛出前端可识别的 ``password_required``。"""
    if info.get("encrypted") and not has_password:
        raise PasswordRequired()


# -- 嵌套压缩包 ---------------------------------------------------------------

#: 允许展开的嵌套包最大体积。再大就不是「顺手看一眼」，应该先解压出来再打开。
MAX_NESTED_SIZE = 2 * 1024 * 1024 * 1024
#: 嵌套包物化区的总容量上限，超出后按最近使用时间淘汰
NESTED_CACHE_BUDGET = 4 * 1024 * 1024 * 1024


def _nested_root() -> str:
    return os.path.join(paths.TMP_DIR, "nested")


def parse_chain(raw: Optional[str]) -> List[str]:
    """把 ``nested`` 参数解析成条目链。

    用 ``|`` 分隔而不是逗号或斜杠：压缩包内的条目名里逗号很常见，斜杠更是必然出现。
    """
    if not raw:
        return []
    return [part for part in raw.split("|") if part]


def _materialize(
    app,
    user: GatewayUser,
    outer_path: str,
    outer_real: str,
    chain: Sequence[str],
    encoding: Optional[str],
    password_token: Optional[str],
) -> str:
    """把嵌套链上的最后一个压缩包取出到本地临时文件，返回该文件路径。

    逐层往里剥：第 1 层从用户的真实文件里取，之后每层都从上一层物化出来的临时文件里取。
    每层都做深度校验，避免「压缩包套一万层」把磁盘和线程耗光。
    """
    security.check_nest_depth(len(chain))

    root = _nested_root()
    os.makedirs(root, mode=0o700, exist_ok=True)

    current_path = outer_real
    current_is_temp = False
    fingerprint = cache_module.fingerprint(outer_real) or "unknown"

    for depth, entry_name in enumerate(chain, start=1):
        security.check_nest_depth(depth)
        digest = hashlib.sha1(
            ("%s|%s" % (fingerprint, "|".join(chain[:depth]))).encode("utf-8", "surrogateescape")
        ).hexdigest()
        target_dir = os.path.join(root, digest)
        target = os.path.join(target_dir, os.path.basename(entry_name) or "nested.bin")

        if not os.path.exists(target):
            os.makedirs(target_dir, mode=0o700, exist_ok=True)
            # 只有最外层需要密码/编码上下文；内层包如果自己也加密，
            # 当前不支持逐层输入密码（见 docs/TASKS.md 的 D20）
            engine = open_archive(
                current_path,
                app.capabilities,
                formats.detect(current_path),
                password=(
                    app.sessions.resolve(user.uid, outer_real, password_token)
                    if (depth == 1 and password_token)
                    else None
                ),
                encoding=encoding if depth == 1 else None,
            )
            try:
                entry = engine.find_entry(entry_name)
                if entry.size and entry.size > MAX_NESTED_SIZE:
                    raise BadRequest(
                        "内层压缩包过大（%s），请先解压出来再打开"
                        % security.human_size(entry.size)
                    )
                partial = target + ".part"
                written = 0
                with engine.open_entry(entry) as source, open(partial, "wb") as sink:
                    while True:
                        chunk = source.read(1024 * 1024)
                        if not chunk:
                            break
                        written += len(chunk)
                        if written > MAX_NESTED_SIZE:
                            raise BadRequest("内层压缩包超过大小上限，请先解压出来再打开")
                        sink.write(chunk)
                os.replace(partial, target)
            except BaseException:
                shutil.rmtree(target_dir, ignore_errors=True)
                raise
            finally:
                engine.close()
        else:
            os.utime(target, None)  # 刷新访问时间，供 LRU 淘汰使用

        current_path = target
        current_is_temp = True

    if not current_is_temp:
        return outer_real
    _prune_nested_cache()
    return current_path


def _prune_nested_cache() -> None:
    """按最近修改时间淘汰嵌套物化文件，把总量压到预算以内。"""
    root = _nested_root()
    entries: List[Tuple[float, int, str]] = []
    total = 0
    try:
        for name in os.listdir(root):
            directory = os.path.join(root, name)
            if not os.path.isdir(directory):
                continue
            size = 0
            newest = 0.0
            for item in os.listdir(directory):
                try:
                    stat_result = os.stat(os.path.join(directory, item))
                except OSError:
                    continue
                size += stat_result.st_size
                newest = max(newest, stat_result.st_mtime)
            entries.append((newest, size, directory))
            total += size
    except OSError:
        return

    entries.sort()
    for _, size, directory in entries:
        if total <= NESTED_CACHE_BUDGET:
            break
        shutil.rmtree(directory, ignore_errors=True)
        total -= size


def cleanup_nested_cache() -> None:
    """服务启动时清扫上次遗留的嵌套物化文件。"""
    shutil.rmtree(_nested_root(), ignore_errors=True)
