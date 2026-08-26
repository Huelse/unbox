"""授权路径解析 —— 「本应用能碰哪些目录」的唯一事实来源。

飞牛的授权模型（官方「授权与文件概览」）：应用以独立应用用户运行，访问用户
存储空间前，需要用户/管理员把目标路径的 ACL 授予该应用用户。因此可访问范围是
三部分的并集：

1. ``TRIM_DATA_SHARE_PATHS``      —— ``config/resource`` 声明、安装时自动创建的应用共享目录
2. ``TRIM_DATA_ACCESSIBLE_PATHS`` —— 管理员在应用设置里授权的目录（启动时注入的快照）
3. ``trim.file.getUserAccessibleFolders`` —— 当前用户在应用内选择授权的目录（运行时可变）

第 3 项必须实时查询：用户可能在页面上刚刚完成授权。查询结果做短 TTL 缓存，
避免每次列目录都打一次平台接口。

**拿到授权路径不等于发起用户本人有权限**，返回内容前还要按发起用户的 uid
调用 ``trim.file.checkUserACL``，见 :func:`ensure_readable` / :func:`ensure_writable`。
"""

from __future__ import annotations

import os
import threading
import time
from typing import Dict, List, Tuple

from . import openapi, paths, security
from .auth import GatewayUser
from .errors import Forbidden
from .log import get as get_logger

log = get_logger("access")

#: 用户授权目录的缓存时间（秒）。用户新授权后最多 5 秒生效，可用 refresh 参数强制刷新。
CACHE_TTL = 5.0

#: 开发模式下允许浏览的根目录，冒号分隔；默认当前用户家目录
DEV_ROOTS_ENV = "UNBOX_DEV_ROOTS"

_lock = threading.Lock()
_cache: Dict[str, Tuple[float, List[str]]] = {}


def _dev_roots() -> List[str]:
    raw = os.environ.get(DEV_ROOTS_ENV)
    if raw:
        return [p for p in raw.split(":") if p]
    return [os.path.expanduser("~")]


def _static_roots() -> List[str]:
    return paths.data_share_paths() + paths.data_accessible_paths()


def roots_for(user: GatewayUser, refresh: bool = False) -> List[str]:
    """返回该用户当前可访问的根目录（realpath、去重）。"""
    if user.is_dev:
        return security.normalize_roots(_static_roots() + _dev_roots())

    key = user.uid
    now = time.monotonic()
    if not refresh:
        with _lock:
            cached = _cache.get(key)
            if cached and now - cached[0] < CACHE_TTL:
                return cached[1]

    dynamic: List[str] = []
    if user.numeric_uid is not None:
        try:
            dynamic = openapi.get_user_accessible_folders(user.numeric_uid)
        except openapi.OpenApiUnavailable as exc:
            # 平台接口不可用时降级到启动快照，而不是让整个应用不可用
            log.warning("查询用户授权目录失败，降级使用环境变量快照：%s", exc)

    resolved = security.normalize_roots(_static_roots() + dynamic)
    with _lock:
        _cache[key] = (now, resolved)
    return resolved


def invalidate(user: GatewayUser) -> None:
    """用户完成一次新授权后主动失效缓存。"""
    with _lock:
        _cache.pop(user.uid, None)


def resolve_read_path(user: GatewayUser, path: str, refresh: bool = False) -> str:
    """校验并返回可读的 realpath。"""
    return security.validate_read_path(path, roots_for(user, refresh=refresh))


def ensure_readable(user: GatewayUser, path: str) -> None:
    """按发起用户的 uid 确认其本人对该路径可读。

    平台接口不可用时不阻断（开发模式 / 老系统），仅记录日志——授权根校验
    :func:`resolve_read_path` 始终生效，是不可绕过的第一道闸。
    """
    if user.numeric_uid is None:
        return
    try:
        results = openapi.check_user_acl(user.numeric_uid, path)
    except openapi.OpenApiUnavailable as exc:
        log.debug("跳过用户 ACL 检查（平台接口不可用）：%s", exc)
        return
    acl = results.get(path)
    if acl is not None and not acl.readable:
        raise Forbidden("你没有读取该路径的权限", detail={"path": path})


def ensure_writable(user: GatewayUser, path: str) -> None:
    """按发起用户的 uid 确认其本人对该目录可写。"""
    if user.numeric_uid is None:
        return
    try:
        results = openapi.check_user_acl(user.numeric_uid, path)
    except openapi.OpenApiUnavailable as exc:
        log.debug("跳过用户 ACL 检查（平台接口不可用）：%s", exc)
        return
    acl = results.get(path)
    if acl is not None and not acl.writable:
        raise Forbidden("你没有向该目录写入的权限", detail={"path": path})


def resolve_write_dir(user: GatewayUser, path: str) -> str:
    """校验解压目标目录：必须已授权、存在、是目录，且发起用户可写。"""
    real = resolve_read_path(user, path, refresh=True)
    if not os.path.isdir(real):
        raise Forbidden("目标位置不是目录：%s" % path, code="dest_not_dir")
    ensure_writable(user, real)
    # 应用运行用户自身也要能写，否则会在任务里才失败
    if not os.access(real, os.W_OK | os.X_OK):
        raise Forbidden(
            "Unbox 对该目录没有写入权限。请在应用内重新对该目录完成授权。",
            code="app_cannot_write",
            detail={"path": path},
        )
    return real
