"""运行时路径解析。

安装到飞牛 fnOS 后，平台通过环境变量提供各类目录；本地开发时这些变量不存在，
统一回退到仓库内的 ``.devrun/`` 目录（已在 .gitignore 中忽略），保证两种模式同一套代码。

安装后的软链关系（官方「应用框架」文档）::

    /var/apps/Unbox/target -> /vol{n}/@appcenter/Unbox   TRIM_APPDEST
    /var/apps/Unbox/etc    -> /vol{n}/@appconf/Unbox     TRIM_PKGETC
    /var/apps/Unbox/var    -> /vol{n}/@appdata/Unbox     TRIM_PKGVAR
    /var/apps/Unbox/tmp    -> /vol{n}/@apptemp/Unbox     TRIM_PKGTMP
    /var/apps/Unbox/home   -> /vol{n}/@apphome/Unbox     TRIM_PKGHOME
"""

from __future__ import annotations

import os
from typing import List, Optional

APP_NAME = os.environ.get("TRIM_APPNAME") or "Unbox"

#: ``app/server/unbox/paths.py`` -> ``app/server``
_SERVER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
#: 仓库/安装包中的 ``app`` 目录，即安装后的 ``TRIM_APPDEST``
_APP_DIR = os.path.dirname(_SERVER_DIR)
#: 仓库根（仅开发模式下有意义）
_REPO_ROOT = os.path.dirname(_APP_DIR)


def _env_dir(name: str, fallback: str) -> str:
    value = os.environ.get(name)
    if value:
        return os.path.abspath(value)
    return os.path.abspath(fallback)


def _dev_root() -> str:
    return os.path.join(_REPO_ROOT, ".devrun")


#: 应用安装目录：安装后为 ``/var/apps/Unbox/target``，开发时为仓库 ``app/``
APP_DEST: str = _env_dir("TRIM_APPDEST", _APP_DIR)

SERVER_DIR: str = os.path.join(APP_DEST, "server") if os.path.isdir(
    os.path.join(APP_DEST, "server")
) else _SERVER_DIR
WWW_DIR: str = os.path.join(APP_DEST, "www")
BIN_DIR: str = os.path.join(APP_DEST, "bin")
LICENSE_DIR: str = os.path.join(APP_DEST, "LICENSES")

#: 配置目录
ETC_DIR: str = _env_dir("TRIM_PKGETC", os.path.join(_dev_root(), "etc"))
#: 持久数据目录（SQLite、日志）
VAR_DIR: str = _env_dir("TRIM_PKGVAR", os.path.join(_dev_root(), "var"))
#: 平台提供的临时目录（与应用安装卷同卷）
TMP_DIR: str = _env_dir("TRIM_PKGTMP", os.path.join(_dev_root(), "tmp"))
#: 用户数据目录
HOME_DIR: str = _env_dir("TRIM_PKGHOME", os.path.join(_dev_root(), "home"))

LOG_DIR: str = os.path.join(VAR_DIR, "logs")
DB_PATH: str = os.path.join(VAR_DIR, "unbox.db")
#: 解压任务的临时暂存根目录（仅在无法与目标同卷时使用）
STAGING_ROOT: str = os.path.join(TMP_DIR, "staging")

#: 统一网关前缀，与 app/ui/config 的 gatewayPrefix 保持一致
GATEWAY_PREFIX: str = os.environ.get("GATEWAY_PREFIX") or "/app/%s" % APP_NAME
#: 网关转发目标 Socket，与 app/ui/config 的 gatewaySocket 保持一致
SOCKET_PATH: str = os.environ.get("SOCKET_PATH") or os.path.join(APP_DEST, "app.sock")

#: 飞牛后端开放 API 的 Unix Socket
OPEN_API_SOCKET: str = "/var/run/trim_open_gateway_apiscope.socket"


def _split_env_paths(name: str) -> List[str]:
    raw = os.environ.get(name) or ""
    return [os.path.abspath(p) for p in raw.split(":") if p.strip()]


def data_share_paths() -> List[str]:
    """``config/resource`` 中 ``data-share`` 声明的目录（安装时由系统创建）。"""
    return _split_env_paths("TRIM_DATA_SHARE_PATHS")


def data_accessible_paths() -> List[str]:
    """用户/管理员在应用设置里授权给本应用的目录。

    注意：这是**启动时**注入的快照。运行中用户新授权的目录需要通过
    ``trim.file.getUserAccessibleFolders`` 查询，见 :mod:`unbox.openapi`。
    """
    return _split_env_paths("TRIM_DATA_ACCESSIBLE_PATHS")


def is_dev_mode() -> bool:
    """未注入 ``TRIM_APPDEST`` 时视为本地开发模式。"""
    return not os.environ.get("TRIM_APPDEST")


def api_token() -> Optional[str]:
    """开放 API 的 Bearer token。

    平台可能在应用重装/重注册后更新它，因此**每次调用都从环境变量现取**，不做缓存。
    """
    return os.environ.get("TRIM_API_TOKEN") or None


def ensure_runtime_dirs() -> None:
    """创建服务运行必需的目录。只建自己的目录，不动用户数据。"""
    for path in (VAR_DIR, LOG_DIR, TMP_DIR, ETC_DIR, STAGING_ROOT):
        os.makedirs(path, mode=0o750, exist_ok=True)
