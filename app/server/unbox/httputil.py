"""HTTP 层辅助：请求解析、JSON/流式响应、静态文件服务。

所有响应显式声明 ``charset=utf-8``；错误响应统一为
``{"error": {"code": ..., "message": ...}}``（README §13）。
"""

from __future__ import annotations

import json
import mimetypes
import os
import posixpath
from http.server import BaseHTTPRequestHandler
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, unquote

from .errors import AppError, BadRequest, NotFound, PayloadTooLarge

#: JSON 请求体上限，接口只传参数不传文件，1MiB 足够
MAX_JSON_BODY = 1024 * 1024

_EXTRA_MIME = {
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".svg": "image/svg+xml",
    ".json": "application/json; charset=utf-8",
    ".woff2": "font/woff2",
    ".webp": "image/webp",
}


class Query:
    """查询串的类型安全读取器。"""

    def __init__(self, raw: str) -> None:
        self._data: Dict[str, List[str]] = parse_qs(raw, keep_blank_values=True)

    def get(self, name: str, default: Optional[str] = None) -> Optional[str]:
        values = self._data.get(name)
        return values[0] if values else default

    def require(self, name: str) -> str:
        value = self.get(name)
        if value is None or value == "":
            raise BadRequest("缺少必要参数：%s" % name)
        return value

    def get_int(self, name: str, default: int) -> int:
        raw = self.get(name)
        if raw is None or raw == "":
            return default
        try:
            return int(raw)
        except ValueError:
            raise BadRequest("参数 %s 必须是整数" % name) from None

    def get_bool(self, name: str, default: bool = False) -> bool:
        raw = self.get(name)
        if raw is None or raw == "":
            return default
        return raw.lower() in ("1", "true", "yes", "on")

    def get_list(self, name: str) -> List[str]:
        return list(self._data.get(name, []))


def read_json_body(handler: BaseHTTPRequestHandler) -> Dict[str, Any]:
    """读取并解析 JSON 请求体，带大小上限。"""
    try:
        length = int(handler.headers.get("Content-Length") or 0)
    except ValueError:
        raise BadRequest("Content-Length 不合法") from None
    if length <= 0:
        return {}
    if length > MAX_JSON_BODY:
        raise PayloadTooLarge()

    raw = handler.rfile.read(length)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise BadRequest("请求体不是合法的 JSON") from None
    if not isinstance(data, dict):
        raise BadRequest("请求体必须是 JSON 对象")
    return data


def _no_store_headers(handler: BaseHTTPRequestHandler) -> None:
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Content-Type-Options", "nosniff")


def write_json(
    handler: BaseHTTPRequestHandler,
    payload: Any,
    status: int = 200,
    extra_headers: Optional[Dict[str, str]] = None,
) -> None:
    """输出 JSON 响应。"""
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    for key, value in (extra_headers or {}).items():
        handler.send_header(key, value)
    _no_store_headers(handler)
    handler.end_headers()
    if handler.command != "HEAD":
        handler.wfile.write(body)


def write_error(handler: BaseHTTPRequestHandler, error: AppError) -> None:
    """输出统一格式的错误响应。"""
    # 499 是 nginx 的「客户端关闭」私有码，不适合真的发出去，降级成 400。
    status = error.status if 100 <= error.status < 600 else 400
    write_json(handler, error.to_dict(), status=status)


def write_bytes(
    handler: BaseHTTPRequestHandler,
    data: bytes,
    content_type: str,
    status: int = 200,
    extra_headers: Optional[Dict[str, str]] = None,
) -> None:
    handler.send_response(status)
    handler.send_header("Content-Type", content_type)
    handler.send_header("Content-Length", str(len(data)))
    for key, value in (extra_headers or {}).items():
        handler.send_header(key, value)
    _no_store_headers(handler)
    handler.end_headers()
    if handler.command != "HEAD":
        handler.wfile.write(data)


def guess_content_type(path: str) -> str:
    ext = os.path.splitext(path)[1].lower()
    if ext in _EXTRA_MIME:
        return _EXTRA_MIME[ext]
    guessed, _ = mimetypes.guess_type(path)
    if guessed is None:
        return "application/octet-stream"
    if guessed.startswith("text/"):
        return guessed + "; charset=utf-8"
    return guessed


def _safe_static_path(root: str, url_path: str) -> str:
    """把 URL 路径映射到静态根目录内的真实路径，拒绝穿越。"""
    decoded = unquote(url_path)
    normalized = posixpath.normpath("/" + decoded.lstrip("/"))
    if normalized in ("/", ""):
        normalized = "/index.html"
    candidate = os.path.realpath(os.path.join(root, normalized.lstrip("/")))
    root_real = os.path.realpath(root)
    if candidate != root_real and not candidate.startswith(root_real + os.sep):
        raise NotFound("静态资源不存在")
    return candidate


def serve_static(handler: BaseHTTPRequestHandler, root: str, url_path: str) -> None:
    """从 ``root`` 提供静态文件；未知路径回退到 ``index.html``（前端单页应用）。"""
    path = _safe_static_path(root, url_path)
    if os.path.isdir(path):
        path = os.path.join(path, "index.html")
    if not os.path.isfile(path):
        fallback = os.path.join(os.path.realpath(root), "index.html")
        if not os.path.isfile(fallback):
            raise NotFound("静态资源不存在")
        path = fallback

    stat_result = os.stat(path)
    etag = '"%x-%x"' % (int(stat_result.st_mtime), stat_result.st_size)
    if handler.headers.get("If-None-Match") == etag:
        handler.send_response(304)
        handler.send_header("ETag", etag)
        handler.end_headers()
        return

    handler.send_response(200)
    handler.send_header("Content-Type", guess_content_type(path))
    handler.send_header("Content-Length", str(stat_result.st_size))
    handler.send_header("ETag", etag)
    # 升级后必须立刻取到新文件，因此只做协商缓存，不做强缓存
    handler.send_header("Cache-Control", "no-cache")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.end_headers()
    if handler.command == "HEAD":
        return
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(64 * 1024)
            if not chunk:
                break
            handler.wfile.write(chunk)
