"""Unbox —— fnOS 压缩包预览与解压工具的后端服务包。

模块职责一览：

- :mod:`unbox.paths`      运行时路径解析（环境变量优先，开发模式回退到仓库内）
- :mod:`unbox.errors`     统一异常与错误码
- :mod:`unbox.log`        日志初始化（写 ``TRIM_PKGVAR/logs``，带轮转）
- :mod:`unbox.auth`       统一网关注入的身份头解析
- :mod:`unbox.security`   路径穿越 / 链接 / 解压炸弹 校验层
- :mod:`unbox.httputil`   HTTP 响应与查询参数辅助
- :mod:`unbox.router`     路由表与网关前缀归一化
- :mod:`unbox.fsbrowse`   NAS 目录浏览（受授权路径约束）
- :mod:`unbox.openapi`    飞牛后端开放 API 客户端（Unix Socket）
"""

__version__ = "1.0.0"
