"""HTTP 路由处理函数。

路由清单见 README §5。所有处理函数从 :class:`unbox.router.RequestContext` 取
身份与参数，异常统一由 :mod:`unbox.server` 转成 ``{"error": {...}}`` 响应。
"""

from __future__ import annotations

from typing import Optional

from . import archive, encoding as encoding_module, fsbrowse, httputil, paths, preview, settings
from .errors import BadRequest, NotFound
from .router import RequestContext, Router


def register(router: Router, app) -> None:
    """把所有路由注册到 ``router`` 上。"""

    @router.get("/api/capabilities")
    def capabilities(ctx: RequestContext) -> None:
        """运行环境能力：哪些格式可用、由哪个引擎承担。"""
        payload = app.capabilities.to_dict()
        payload["gateway_prefix"] = app.gateway_prefix
        payload["version"] = _version()
        payload["settings"] = settings.to_dict()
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

    # -- 压缩包 -------------------------------------------------------------

    @router.get("/api/archive/list")
    def archive_list(ctx: RequestContext) -> None:
        """懒加载列出压缩包内某一层目录。"""
        result = archive.list_level(
            app,
            ctx.user,
            ctx.query.require("path"),
            inner=ctx.query.get("inner") or "",
            encoding=_normalize_encoding(ctx.query.get("encoding")),
            password_token=ctx.query.get("password_token"),
            refresh=ctx.query.get_bool("refresh"),
            chain=archive.parse_chain(ctx.query.get("nested")),
        )
        headers = {}
        if result["info"].get("solid"):
            # 固实包随机读取很慢，让前端提前给用户一个「会比较慢」的心理预期
            headers["X-Solid-Warning"] = "1"
        httputil.write_json(ctx.handler, result, extra_headers=headers)

    @router.post("/api/archive/password")
    def archive_password(ctx: RequestContext) -> None:
        """校验压缩包密码，成功后返回内存会话 token。"""
        body = httputil.read_json_body(ctx.handler)
        path = body.get("path")
        password = body.get("password")
        if not path or not isinstance(path, str):
            raise BadRequest("缺少必要参数：path")
        if not isinstance(password, str):
            raise BadRequest("缺少必要参数：password")
        token = archive.verify_password(app, ctx.user, path, password)
        httputil.write_json(ctx.handler, {"password_token": token})

    @router.get("/api/archive/preview")
    def archive_preview(ctx: RequestContext) -> None:
        """流式预览压缩包内的单个文件（文本转 UTF-8 / 图片透传）。"""
        preview.serve(
            ctx.handler,
            app,
            ctx.user,
            ctx.query.require("path"),
            ctx.query.require("entry"),
            encoding=_normalize_encoding(ctx.query.get("encoding")),
            password_token=ctx.query.get("password_token"),
            chain=archive.parse_chain(ctx.query.get("nested")),
        )

    @router.get("/api/archive/encodings")
    def archive_encodings(ctx: RequestContext) -> None:
        """可选的文件名编码候选列表。"""
        httputil.write_json(ctx.handler, {"candidates": encoding_module.candidate_list()})

    # -- 任务 ---------------------------------------------------------------

    @router.post("/api/tasks/extract")
    def tasks_extract(ctx: RequestContext) -> None:
        """提交解压任务。``entries`` 为空表示整包解压。"""
        body = httputil.read_json_body(ctx.handler)
        path = body.get("path")
        dest = body.get("dest")
        if not isinstance(path, str) or not path:
            raise BadRequest("缺少必要参数：path")
        if not isinstance(dest, str) or not dest:
            raise BadRequest("缺少必要参数：dest")

        entries = body.get("entries")
        if entries is not None:
            if not isinstance(entries, list) or not all(isinstance(e, str) for e in entries):
                raise BadRequest("entries 必须是字符串数组")
            if len(entries) > 20000:
                raise BadRequest("一次勾选的条目过多，请改为整包解压")

        task = app.tasks.submit(
            ctx.user,
            path,
            dest,
            entries=entries,
            conflict=body.get("conflict") or "skip",
            encoding=_normalize_encoding(body.get("encoding")),
            password_token=body.get("password_token"),
        )
        httputil.write_json(ctx.handler, {"task_id": task.id, "task": task.to_dict()}, status=202)

    @router.get("/api/tasks")
    def tasks_list(ctx: RequestContext) -> None:
        """当前用户的任务列表（按 uid 隔离）。"""
        limit = max(1, min(200, ctx.query.get_int("limit", 50)))
        httputil.write_json(ctx.handler, {"tasks": app.tasks.list_for(ctx.user, limit=limit)})

    @router.delete("/api/tasks")
    def tasks_clear(ctx: RequestContext) -> None:
        """清空已结束的任务历史。"""
        removed = app.tasks.clear_history(ctx.user)
        httputil.write_json(ctx.handler, {"removed": removed})

    @router.get("/api/tasks/{task_id}")
    def tasks_detail(ctx: RequestContext) -> None:
        task = app.tasks.get(ctx.user, ctx.params["task_id"])
        httputil.write_json(ctx.handler, task.to_dict())

    @router.post("/api/tasks/{task_id}/cancel")
    def tasks_cancel(ctx: RequestContext) -> None:
        task = app.tasks.cancel(ctx.user, ctx.params["task_id"])
        httputil.write_json(ctx.handler, task.to_dict())

    @router.get("/api/health", public=True)
    def health(ctx: RequestContext) -> None:
        """存活探针。免身份校验——它不返回任何用户数据，且要能被外部监控直接调用。"""
        httputil.write_json(ctx.handler, {"ok": True, "version": _version()})

    def api_not_found(ctx: RequestContext) -> None:
        """``/api/`` 下未匹配的路径必须返回 JSON 404，而不是掉进前端 SPA 回退。"""
        raise NotFound("接口不存在：%s" % ctx.path)

    for method in ("GET", "POST", "DELETE"):
        router.add(method, "/api/*", api_not_found)

    @router.get("/*")
    def static_files(ctx: RequestContext) -> None:
        """前端静态资源；未知路径回退 index.html 交给前端路由。"""
        httputil.serve_static(ctx.handler, paths.WWW_DIR, ctx.params.get("rest") or "/")


def _normalize_encoding(value) -> Optional[str]:
    """``auto`` / 空值表示「自动探测」，其余必须是已知候选，防止把任意字符串传进 codecs。"""
    if not value or not isinstance(value, str) or value.lower() == "auto":
        return None
    normalized = value.lower().replace("_", "-")
    known = {c.lower().replace("_", "-"): c for c in encoding_module.candidate_list()}
    if normalized not in known:
        raise BadRequest("不支持的编码：%s" % value)
    return known[normalized]


def _version() -> str:
    from . import __version__

    return __version__
