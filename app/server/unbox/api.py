"""HTTP 路由处理函数。

路由清单见 README §5。所有处理函数从 :class:`unbox.router.RequestContext` 取
身份与参数，异常统一由 :mod:`unbox.server` 转成 ``{"error": {...}}`` 响应。
"""

from __future__ import annotations

from . import fsbrowse, httputil, paths
from .errors import NotFound
from .router import RequestContext, Router


def register(router: Router, app) -> None:
    """把所有路由注册到 ``router`` 上。"""

    @router.get("/api/capabilities")
    def capabilities(ctx: RequestContext) -> None:
        """运行环境能力：哪些格式可用、由哪个引擎承担。"""
        payload = app.capabilities.to_dict()
        payload["gateway_prefix"] = app.gateway_prefix
        payload["version"] = _version()
        httputil.write_json(ctx.handler, payload)

    @router.get("/api/session")
    def session(ctx: RequestContext) -> None:
        """当前登录用户，前端用它显示身份与判断是否为管理员。"""
        httputil.write_json(
            ctx.handler,
            {
                "uid": ctx.user.uid,
                "username": ctx.user.username,
                "is_admin": ctx.user.is_admin,
                "dev_mode": ctx.user.is_dev,
                "app_name": paths.APP_NAME,
            },
        )

    @router.get("/api/fs/list")
    def fs_list(ctx: RequestContext) -> None:
        """浏览 NAS 目录（仅限已授权范围）。不带 path 时返回授权根列表。"""
        result = fsbrowse.list_dir(
            ctx.user,
            ctx.query.get("path"),
            refresh=ctx.query.get_bool("refresh"),
            archives_only=ctx.query.get_bool("archives_only"),
        )
        httputil.write_json(ctx.handler, result)

    @router.get("/api/health")
    def health(ctx: RequestContext) -> None:
        """存活探针，``cmd/main status`` 之外的补充检查手段。"""
        httputil.write_json(ctx.handler, {"ok": True})

    def api_not_found(ctx: RequestContext) -> None:
        """``/api/`` 下未匹配的路径必须返回 JSON 404，而不是掉进前端 SPA 回退。"""
        raise NotFound("接口不存在：%s" % ctx.path)

    for method in ("GET", "POST", "DELETE"):
        router.add(method, "/api/*", api_not_found)

    @router.get("/*")
    def static_files(ctx: RequestContext) -> None:
        """前端静态资源；未知路径回退 index.html 交给前端路由。"""
        httputil.serve_static(ctx.handler, paths.WWW_DIR, ctx.params.get("rest") or "/")


def _version() -> str:
    from . import __version__

    return __version__
