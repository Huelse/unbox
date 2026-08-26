"""路由表与统一网关前缀归一化。

统一网关把 ``/app/Unbox/...`` 转发到应用 Socket 时**保留完整路径**，而本地开发
直连时又没有这个前缀。路由匹配前先做一次归一化，两种访问方式共用一套路由表
（官方 Notepad 示例同时注册 ``/`` 与 ``GATEWAY_PREFIX`` 两套路由，这里改为
「归一化后只注册一套」，避免路由表重复）。

路径模板支持 ``{name}`` 占位，匹配单个路径段；``*`` 结尾表示匹配剩余全部路径，
捕获到 ``rest`` 参数中。
"""

from __future__ import annotations

import re
from typing import Callable, Dict, List, NamedTuple, Optional, Pattern, Tuple

from .errors import NotFound

#: 路由处理函数：接收请求上下文，自行写响应
Handler = Callable[["RequestContext"], None]


class RequestContext:
    """单次请求的上下文，由 :class:`unbox.server.UnboxHandler` 构造。"""

    __slots__ = ("handler", "method", "path", "query", "params", "user", "app")

    def __init__(self, handler, method, path, query, params, user, app) -> None:
        self.handler = handler
        self.method = method
        self.path = path
        self.query = query
        self.params = params
        self.user = user
        self.app = app


class Route(NamedTuple):
    method: str
    regex: Pattern[str]
    handler: Handler
    template: str
    #: 是否免身份校验。只有存活探针这类不返回任何用户数据的接口才该置为 True
    public: bool = False


def _compile(template: str) -> Pattern[str]:
    """把 ``/api/tasks/{task_id}`` 编译成正则。"""
    if template.endswith("/*"):
        prefix = template[:-2]
        return re.compile(r"^%s(?P<rest>/.*)?$" % re.escape(prefix))

    parts: List[str] = []
    for segment in template.strip("/").split("/"):
        if segment.startswith("{") and segment.endswith("}"):
            parts.append(r"(?P<%s>[^/]+)" % segment[1:-1])
        else:
            parts.append(re.escape(segment))
    return re.compile(r"^/%s/?$" % "/".join(parts))


class Router:
    """极简路由表。"""

    def __init__(self, gateway_prefix: str) -> None:
        self.gateway_prefix = gateway_prefix.rstrip("/")
        self._routes: List[Route] = []

    def add(self, method: str, template: str, handler: Handler, public: bool = False) -> None:
        self._routes.append(
            Route(method.upper(), _compile(template), handler, template, public)
        )

    def get(self, template: str, public: bool = False) -> Callable[[Handler], Handler]:
        return self._decorator("GET", template, public)

    def post(self, template: str, public: bool = False) -> Callable[[Handler], Handler]:
        return self._decorator("POST", template, public)

    def delete(self, template: str, public: bool = False) -> Callable[[Handler], Handler]:
        return self._decorator("DELETE", template, public)

    def _decorator(
        self, method: str, template: str, public: bool = False
    ) -> Callable[[Handler], Handler]:
        def wrapper(func: Handler) -> Handler:
            self.add(method, template, func, public)
            return func

        return wrapper

    def normalize(self, path: str) -> str:
        """剥掉统一网关前缀，返回应用内部路径（始终以 ``/`` 开头）。"""
        prefix = self.gateway_prefix
        if prefix and path.startswith(prefix):
            remainder = path[len(prefix):]
            if remainder == "" or remainder.startswith("/"):
                return remainder or "/"
        return path or "/"

    def resolve(self, method: str, path: str) -> Tuple[Route, Dict[str, str]]:
        """匹配路由；路径存在但方法不符时抛 405 语义的 :class:`NotFound` 变体。"""
        method = method.upper()
        path_matched = False
        for route in self._routes:
            match = route.regex.match(path)
            if not match:
                continue
            path_matched = True
            # HEAD 复用 GET 的处理函数，由响应层跳过 body
            if route.method == method or (method == "HEAD" and route.method == "GET"):
                params = {k: v for k, v in match.groupdict().items() if v is not None}
                return route, params

        if path_matched:
            raise NotFound("该接口不支持 %s 方法" % method, code="method_not_allowed", status=405)
        raise NotFound("接口不存在：%s" % path)

    def templates(self) -> List[str]:
        """已注册的路由清单，用于诊断。"""
        return ["%s %s" % (r.method, r.template) for r in self._routes]


def find_optional(params: Dict[str, str], name: str) -> Optional[str]:
    return params.get(name)
