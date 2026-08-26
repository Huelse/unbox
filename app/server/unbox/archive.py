"""压缩包服务层：打开、列目录（带缓存）、密码校验。

把「授权校验 → 选引擎 → 取密码 → 列条目 → 缓存」这条链路收在一处，
HTTP 层（:mod:`unbox.api`）与任务层（:mod:`unbox.tasks`）都从这里取引擎，
避免两边各写一份授权检查。
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional, Tuple

from . import access, cache as cache_module, encoding as encoding_module, formats, security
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
) -> Tuple[ArchiveEngine, str]:
    """打开压缩包，返回 ``(引擎, realpath)``。调用方负责 ``close()``。"""
    real = resolve_archive(user, path)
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


def _cache_key(real_path: str, encoding: Optional[str]) -> Optional[str]:
    """索引缓存键：文件指纹 + 选定编码（换编码 = 换一套名字，必须分开缓存）。"""
    fingerprint = cache_module.fingerprint(real_path)
    if fingerprint is None:
        return None
    return "%s:%s" % (fingerprint, encoding or "auto")


def load_index(
    app,
    user: GatewayUser,
    path: str,
    encoding: Optional[str] = None,
    password_token: Optional[str] = None,
    refresh: bool = False,
) -> Dict[str, Any]:
    """取得压缩包的完整索引（``{"info": ..., "entries": [...]}``），优先走缓存。"""
    real = resolve_archive(user, path)

    # 用到密码的压缩包**完全不走缓存**：缓存按文件指纹作键，与用户无关，
    # 一旦把「解密后的目录树」写进去，另一个没有密码的用户就能直接读到它。
    password = app.sessions.resolve(user.uid, real, password_token) if password_token else None
    key = None if password else _cache_key(real, encoding)

    if key and not refresh:
        cached = app.cache.get(key)
        if cached is not None:
            return cached

    engine, _ = open_engine(app, user, path, encoding=encoding, password=password)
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
    depth: int = 1,
) -> Dict[str, Any]:
    """列出压缩包内某一层目录（懒加载）。"""
    security.check_nest_depth(depth)
    index = load_index(
        app, user, path, encoding=encoding, password_token=password_token, refresh=refresh
    )
    entries = _entries_from_index(index)
    inner = (inner or "").strip("/")

    level = build_tree_level(entries, inner)
    if inner and not level and not any(e.name == inner for e in entries):
        raise NotFound("压缩包内不存在该目录：%s" % inner)

    info = dict(index["info"])
    info["encoding_candidates"] = encoding_module.candidate_list()
    return {
        "path": path,
        "inner": inner,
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
