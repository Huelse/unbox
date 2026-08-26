"""飞牛 fnOS 后端开放 API 客户端。

所有后端能力统一走 ``POST /api/v1/trimapp``，且只能通过本机 Unix Socket
``/var/run/trim_open_gateway_apiscope.socket`` 访问，鉴权用 ``TRIM_API_TOKEN``
（每次现取，不缓存、不落盘、不下发前端）。

本应用声明并使用的 scope（``config/resource`` 中的 ``api-scope``）：

- ``trim.file.userAccess`` —— 查询/删除当前用户授权给本应用的目录
- ``trim.file.userAcl``    —— 按发起用户的 uid 检查目标路径读写权限
- ``trim.file.path``       —— 把 ``/vol1/...`` 转成用户可读的语义化路径

平台不可用（本地开发、socket 不存在、token 缺失）时，所有方法返回「未知」
而不是抛错，由调用方决定降级策略。
"""

from __future__ import annotations

import http.client
import json
import os
import socket
import time
from typing import Dict, List, NamedTuple, Optional, Sequence, Union

from . import paths
from .log import get as get_logger

log = get_logger("openapi")

#: 单次调用超时（秒）。平台接口都是本机调用，超过 5s 视为异常。
TIMEOUT = 5.0


class OpenApiUnavailable(RuntimeError):
    """平台开放 API 当前不可用（开发模式或平台未就绪）。"""


class _UnixHTTPConnection(http.client.HTTPConnection):
    """把 HTTP 请求发到 Unix Socket 上。"""

    def __init__(self, socket_path: str, timeout: float = TIMEOUT) -> None:
        super().__init__("localhost", timeout=timeout)
        self._socket_path = socket_path

    def connect(self) -> None:  # noqa: D102 - 覆写标准库
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._socket_path)
        self.sock = sock


class AclResult(NamedTuple):
    path: str
    readable: bool
    writable: bool
    deletable: bool


def available() -> bool:
    """平台开放 API 是否可用。"""
    return bool(paths.api_token()) and os.path.exists(paths.OPEN_API_SOCKET)


def call(req: str, data: Optional[dict] = None) -> dict:
    """调用一个后端能力，返回 ``data`` 字段。

    :raises OpenApiUnavailable: 平台不可用或调用失败
    """
    token = paths.api_token()
    if not token or not os.path.exists(paths.OPEN_API_SOCKET):
        raise OpenApiUnavailable("平台开放 API 不可用")

    payload = json.dumps(
        {
            "reqId": "%d" % int(time.time() * 1000),
            "req": req,
            "appName": paths.APP_NAME,
            "data": data or {},
        },
        ensure_ascii=False,
    ).encode("utf-8")

    conn = _UnixHTTPConnection(paths.OPEN_API_SOCKET)
    try:
        conn.request(
            "POST",
            "/api/v1/trimapp",
            body=payload,
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer %s" % token,
                "Content-Length": str(len(payload)),
            },
        )
        response = conn.getresponse()
        raw = response.read()
        if response.status != 200:
            raise OpenApiUnavailable("%s 返回 HTTP %d" % (req, response.status))
    except (OSError, http.client.HTTPException) as exc:
        raise OpenApiUnavailable("调用 %s 失败：%s" % (req, exc)) from None
    finally:
        conn.close()

    try:
        body = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise OpenApiUnavailable("%s 返回的不是合法 JSON" % req) from None

    if body.get("code") != 0:
        raise OpenApiUnavailable(
            "%s 返回业务错误 code=%s msg=%s" % (req, body.get("code"), body.get("msg"))
        )
    return body.get("data") or {}


def get_user_accessible_folders(uid: int) -> List[str]:
    """查询当前用户授权给本应用的目录列表。"""
    data = call("trim.file.getUserAccessibleFolders", {"uid": uid})
    paths_ = data.get("paths")
    return [p for p in paths_ if isinstance(p, str)] if isinstance(paths_, list) else []


def del_user_accessible_folder(uid: int, path: str) -> bool:
    """删除一条用户授权目录。"""
    data = call("trim.file.delUserAccessibleFolder", {"uid": uid, "path": path})
    return bool(data.get("suc"))


def check_user_acl(uid: int, path: Union[str, Sequence[str]]) -> Dict[str, AclResult]:
    """按发起用户的 uid 检查路径读/写/删权限。

    授权只是把 ACL 授予**应用运行用户**，不代表发起用户本人有权限，
    因此返回列表、预览、写入前都要再查一次（官方「文件权限检查」文档）。
    """
    data = call("trim.file.checkUserACL", {"uid": uid, "path": path})
    results: Dict[str, AclResult] = {}
    items = data if isinstance(data, list) else data.get("result") or []
    for item in items:
        if not isinstance(item, dict) or "path" not in item:
            continue
        results[item["path"]] = AclResult(
            path=item["path"],
            readable=bool(item.get("readable")),
            writable=bool(item.get("writable")),
            deletable=bool(item.get("deletable")),
        )
    return results


def convert_paths(path: Union[str, Sequence[str]], language: str = "zh-CN") -> Dict[str, str]:
    """把 ``/vol1/...`` 内部路径转成语义化展示路径，失败时返回空映射。"""
    try:
        data = call("trim.file.convertPath", {"path": path, "language": language})
    except OpenApiUnavailable as exc:
        log.debug("路径转换不可用：%s", exc)
        return {}
    result = data.get("result") or []
    return {
        item["path"]: item.get("semanticPath") or item["path"]
        for item in result
        if isinstance(item, dict) and "path" in item
    }
