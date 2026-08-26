"""统一网关注入的用户身份解析。

统一网关在校验 NAS 登录态之后，向应用转发以下请求头（官方「统一网关」文档）::

    X-Trim-Userid: 1000
    X-Trim-Isadmin: true
    X-Trim-Username: admin

**只信任这三个头**，绝不接受客户端自带的 uid 参数。本地开发（无网关）时回退到
``dev`` 用户，且只在 :func:`unbox.paths.is_dev_mode` 为真时允许回退。
"""

from __future__ import annotations

from typing import Mapping, NamedTuple, Optional

from . import paths
from .errors import Unauthorized

HEADER_UID = "X-Trim-Userid"
HEADER_ISADMIN = "X-Trim-Isadmin"
HEADER_USERNAME = "X-Trim-Username"

DEV_USER_ID = "dev"
DEV_USER_NAME = "dev"


class GatewayUser(NamedTuple):
    """网关身份上下文。"""

    uid: str
    username: str
    is_admin: bool
    #: 数值 uid，开放 API（checkUserACL 等）要求 number 类型；开发模式下为 None
    numeric_uid: Optional[int]

    @property
    def is_dev(self) -> bool:
        return self.numeric_uid is None


def anonymous() -> GatewayUser:
    """公开接口用的空身份。绝不能用它去访问任何用户数据。"""
    return GatewayUser("", "", False, None)


def from_headers(headers: Mapping[str, str]) -> GatewayUser:
    """从请求头解析身份；缺失且非开发模式时抛 :class:`Unauthorized`。"""
    raw_uid = (headers.get(HEADER_UID) or "").strip()
    username = (headers.get(HEADER_USERNAME) or "").strip()
    is_admin = (headers.get(HEADER_ISADMIN) or "").strip().lower() == "true"

    if not raw_uid:
        if paths.is_dev_mode():
            return GatewayUser(DEV_USER_ID, DEV_USER_NAME, True, None)
        raise Unauthorized("请通过飞牛 fnOS 桌面打开本应用")

    try:
        numeric_uid = int(raw_uid)
    except ValueError:
        raise Unauthorized("网关返回的用户标识无法识别") from None

    return GatewayUser(raw_uid, username or raw_uid, is_admin, numeric_uid)
