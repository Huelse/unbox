"""HTTP 服务：``http.server`` 多线程版，支持 Unix Socket 与 TCP 双模式。

生产环境走统一网关：只监听 ``${TRIM_APPDEST}/app.sock``，**绝不对外开端口**。
本地开发用 ``--port`` 监听回环 TCP。

标准库的 :class:`http.server.HTTPServer` 假定 ``server_address`` 是
``(host, port)``，在 ``AF_UNIX`` 下会崩；:class:`UnixHTTPServer` 覆写了绑定与
地址格式化两处。
"""

from __future__ import annotations

import os
import signal
import socket
import socketserver
import stat
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional, Tuple
from urllib.parse import urlsplit

from . import auth, httputil, paths
from .app import Application
from .errors import AppError, BadRequest
from .log import get as get_logger
from .router import RequestContext

log = get_logger("server")

#: 单个请求的读超时（秒），防止半开连接占满线程
REQUEST_TIMEOUT = 300


class UnboxHandler(BaseHTTPRequestHandler):
    """把请求分发到 :class:`unbox.router.Router`。"""

    server_version = "Unbox"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    timeout = REQUEST_TIMEOUT

    # 由 server 注入
    application: Application

    def address_string(self) -> str:
        """AF_UNIX 下 ``client_address`` 是空串，标准库实现会抛异常。"""
        client = self.client_address
        if isinstance(client, tuple) and client:
            return str(client[0])
        return "unix"

    def log_message(self, format: str, *args) -> None:  # noqa: A002 - 覆写标准库
        log.debug("%s %s", self.address_string(), format % args)

    def log_error(self, format: str, *args) -> None:  # noqa: A002
        log.warning("%s %s", self.address_string(), format % args)

    # -- 分发 ---------------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802 - 标准库命名
        self._dispatch("GET")

    def do_HEAD(self) -> None:  # noqa: N802
        self._dispatch("HEAD")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def do_DELETE(self) -> None:  # noqa: N802
        self._dispatch("DELETE")

    def do_OPTIONS(self) -> None:  # noqa: N802
        # 同源访问，不需要 CORS；仅回应允许的方法供客户端探测
        self.send_response(204)
        self.send_header("Allow", "GET, HEAD, POST, DELETE, OPTIONS")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _dispatch(self, method: str) -> None:
        app = self.application
        split = urlsplit(self.path)
        internal_path = app.router.normalize(split.path)
        query = httputil.Query(split.query)

        try:
            # 先匹配路由再取身份：存活探针这类公开接口不该因为缺少网关头就 401，
            # 否则外部监控和 cmd/main 的自检都没法用。
            route, params = app.router.resolve(method, internal_path)
            user = (
                auth.anonymous() if route.public else auth.from_headers(self.headers)
            )
            ctx = RequestContext(self, method, internal_path, query, params, user, app)
            route.handler(ctx)
        except AppError as exc:
            self._safe_error(exc)
        except BrokenPipeError:
            # 前端取消请求（切页、关窗）是常态，不当作错误
            log.debug("客户端提前断开：%s %s", method, internal_path)
        except Exception:  # noqa: BLE001 - 兜底，绝不能让线程带着异常退出
            log.exception("处理 %s %s 时发生未捕获异常", method, internal_path)
            self._safe_error(AppError())

    def _safe_error(self, error: AppError) -> None:
        """响应头已发出时无法再改状态码，只记日志。"""
        try:
            httputil.write_error(self, error)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:  # noqa: BLE001
            log.exception("写错误响应失败")


class _ThreadingMixin(socketserver.ThreadingMixIn):
    daemon_threads = True
    #: 停止时不等业务线程，由 Application.shutdown 负责收敛任务
    block_on_close = False


class TcpServer(_ThreadingMixin, ThreadingHTTPServer):
    """本地开发用的 TCP 服务。"""

    allow_reuse_address = True


class UnixHTTPServer(_ThreadingMixin, ThreadingHTTPServer):
    """监听 Unix Socket 的 HTTP 服务（统一网关的转发目标）。"""

    address_family = socket.AF_UNIX
    allow_reuse_address = False

    def server_bind(self) -> None:
        """跳过 :class:`HTTPServer` 的 ``getfqdn`` 逻辑（它假定地址是 host/port）。"""
        socket_path = self.server_address
        # 上次进程未清理干净的残留 socket 会让 bind 报「地址已被占用」
        if os.path.exists(socket_path):
            if stat.S_ISSOCK(os.stat(socket_path).st_mode):
                os.unlink(socket_path)
            else:
                raise OSError("%s 已存在且不是 socket，拒绝覆盖" % socket_path)

        os.makedirs(os.path.dirname(socket_path), exist_ok=True)
        socketserver.TCPServer.server_bind(self)
        # 网关以 root 或系统用户身份连接，同组可读写即可
        os.chmod(socket_path, 0o660)
        self.server_name = "unix"
        self.server_port = 0

    def server_close(self) -> None:
        super().server_close()
        try:
            os.unlink(self.server_address)
        except OSError:
            pass


def _build_handler(app: Application):
    return type("BoundUnboxHandler", (UnboxHandler,), {"application": app})


def create_server(
    app: Application,
    socket_path: Optional[str] = None,
    port: Optional[int] = None,
    host: str = "127.0.0.1",
) -> Tuple[socketserver.BaseServer, str]:
    """按参数创建服务实例，返回 ``(server, 可读的监听描述)``。"""
    handler_class = _build_handler(app)
    if port is not None:
        server = TcpServer((host, port), handler_class)
        return server, "http://%s:%d%s" % (host, server.server_address[1], app.gateway_prefix)
    if not socket_path:
        raise BadRequest("必须指定 --socket 或 --port")
    server = UnixHTTPServer(socket_path, handler_class)
    return server, "unix:%s" % socket_path


def serve(
    socket_path: Optional[str] = None,
    port: Optional[int] = None,
    host: str = "127.0.0.1",
    gateway_prefix: Optional[str] = None,
) -> int:
    """启动服务并阻塞，直到收到 SIGTERM/SIGINT。"""
    app = Application(gateway_prefix=gateway_prefix)
    app.startup()

    server, description = create_server(app, socket_path=socket_path, port=port, host=host)
    log.info("Unbox 开始监听 %s（网关前缀 %s）", description, app.gateway_prefix)

    stopping = threading.Event()

    def _handle_signal(signum, _frame) -> None:
        if stopping.is_set():
            return
        stopping.set()
        log.info("收到信号 %s，开始停止服务", signum)
        # shutdown() 会阻塞直到 serve_forever 退出，必须在别的线程里调
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close()
        app.shutdown()
        log.info("服务已停止")
    return 0


def main(argv: Optional[list] = None) -> int:
    """命令行入口，供 ``app/server/server.py`` 调用。"""
    import argparse

    parser = argparse.ArgumentParser(prog="unbox", description="Unbox 压缩包预览与解压服务")
    parser.add_argument("--socket", help="监听的 Unix Socket 路径（生产模式）")
    parser.add_argument("--port", type=int, help="监听的 TCP 端口（仅本地开发）")
    parser.add_argument("--host", default="127.0.0.1", help="TCP 监听地址，默认仅回环")
    parser.add_argument("--prefix", help="统一网关前缀，默认 /app/<appname>")
    parser.add_argument("--log-level", default=os.environ.get("UNBOX_LOG_LEVEL", "INFO"))
    parser.add_argument("--check", action="store_true", help="只做启动自检后退出")
    args = parser.parse_args(argv)

    from . import log as log_module

    log_module.setup(args.log_level)

    if args.check:
        app = Application(gateway_prefix=args.prefix)
        app.startup()
        app.shutdown()
        print("自检通过：%s" % ", ".join(app.router.templates()))
        return 0

    socket_path = args.socket
    if args.port is None and not socket_path:
        socket_path = paths.SOCKET_PATH

    try:
        return serve(
            socket_path=socket_path,
            port=args.port,
            host=args.host,
            gateway_prefix=args.prefix,
        )
    except OSError as exc:
        log.error("服务启动失败：%s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
