"""NAS 目录浏览（``/api/fs/list``）。

只在**已授权根目录**内浏览：未传 ``path`` 时返回授权根列表（附语义化名称），
传了 ``path`` 时列出其下一层内容。目录项的排序为「目录在前、按名称自然序」，
与文件管理器的直觉一致。
"""

from __future__ import annotations

import os
from typing import Dict, List, Optional

from . import access, formats, openapi, security
from .auth import GatewayUser
from .errors import Forbidden, NotFound
from .log import get as get_logger

log = get_logger("fsbrowse")

#: 单次返回的最大条目数，防止十万级目录把响应撑爆
MAX_ENTRIES = 5000


def _semantic_names(paths_: List[str]) -> Dict[str, str]:
    if not paths_:
        return {}
    try:
        return openapi.convert_paths(paths_)
    except Exception as exc:  # 展示层能力，失败不影响功能
        log.debug("语义化路径转换失败：%s", exc)
        return {}


def list_roots(user: GatewayUser, refresh: bool = False) -> dict:
    """返回当前用户授权给本应用的根目录列表。"""
    roots = access.roots_for(user, refresh=refresh)
    semantic = _semantic_names(roots)
    return {
        "is_root_level": True,
        "path": None,
        "parent": None,
        "entries": [
            {
                "name": semantic.get(root) or os.path.basename(root) or root,
                "path": root,
                "is_dir": True,
                "is_archive": False,
                "size": 0,
                "mtime": _mtime(root),
                "display_path": semantic.get(root) or root,
            }
            for root in roots
            if os.path.isdir(root)
        ],
        "truncated": False,
    }


def _mtime(path: str) -> Optional[int]:
    try:
        return int(os.stat(path).st_mtime)
    except OSError:
        return None


def _parent_within_roots(real: str, roots: List[str]) -> Optional[str]:
    """返回上级目录；已经是授权根时返回 ``None``（前端据此显示「返回根列表」）。"""
    if real in roots:
        return None
    parent = os.path.dirname(real)
    if parent and parent != real and security.is_within(parent, roots):
        return parent
    return None


def list_dir(
    user: GatewayUser,
    path: Optional[str],
    refresh: bool = False,
    archives_only: bool = False,
) -> dict:
    """列出目录内容。``path`` 为空时返回授权根列表。"""
    if not path:
        return list_roots(user, refresh=refresh)

    roots = access.roots_for(user, refresh=refresh)
    real = security.validate_read_path(path, roots)
    access.ensure_readable(user, real)

    if not os.path.exists(real):
        raise NotFound("路径不存在：%s" % path)
    if not os.path.isdir(real):
        raise Forbidden("该路径不是目录：%s" % path, code="not_a_dir")

    entries: List[dict] = []
    truncated = False
    try:
        with os.scandir(real) as iterator:
            for item in iterator:
                if len(entries) >= MAX_ENTRIES:
                    truncated = True
                    break
                entry = _describe(item)
                if entry is None:
                    continue
                if archives_only and not entry["is_dir"] and not entry["is_archive"]:
                    continue
                entries.append(entry)
    except PermissionError:
        raise Forbidden(
            "Unbox 没有读取该目录的权限。请在应用内重新对它完成授权。",
            code="app_cannot_read",
            detail={"path": path},
        ) from None
    except OSError as exc:
        raise NotFound("无法读取目录：%s" % exc) from None

    entries.sort(key=lambda e: (not e["is_dir"], e["name"].lower()))

    return {
        "is_root_level": False,
        "path": real,
        "parent": _parent_within_roots(real, roots),
        "entries": entries,
        "truncated": truncated,
    }


def _describe(item: os.DirEntry) -> Optional[dict]:
    """把一个目录项转成 API 结构；无法 stat 的项直接跳过。"""
    name = item.name
    if name.startswith("."):
        # 隐藏文件（含 fnOS 的 @ 系统目录已在授权层之外）默认不展示
        return None
    try:
        # follow_symlinks=False：软链指向哪里由后续 realpath 校验决定，
        # 这里只描述条目本身，避免对失效链接抛异常
        is_dir = item.is_dir(follow_symlinks=True)
        stat_result = item.stat(follow_symlinks=True)
    except OSError:
        return None

    return {
        "name": name,
        "path": item.path,
        "is_dir": is_dir,
        "is_archive": (not is_dir) and formats.is_archive(item.path, name),
        "format": None if is_dir else formats.from_extension(name),
        "size": 0 if is_dir else stat_result.st_size,
        "mtime": int(stat_result.st_mtime),
    }
