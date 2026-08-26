"""压缩包内单文件预览。

不解开整包，只把目标条目的字节流取出来直接回给浏览器：

- **文本**：探测编码转成 UTF-8，最多取前 5 MB（超出部分截断并置 ``X-Truncated``）；
- **图片**：原样透传，由浏览器渲染，同样有大小上限；
- **其他**：拒绝并给出中文说明——在线预览一个 mkv 没有意义，且会白白占用 NAS 带宽。

固实包（7z solid / tar.gz）取任意条目都要从头解流，响应头带 ``X-Solid-Warning``，
前端据此提示用户「这次会慢一些」。
"""

from __future__ import annotations

import os
from typing import Optional, Sequence, Tuple

from . import archive, encoding as encoding_module, httputil, security
from .auth import GatewayUser
from .engines.base import KIND_FILE
from .errors import BadRequest, NotFound, PayloadTooLarge, UnsupportedFormat
from .log import get as get_logger

log = get_logger("preview")

#: 文本预览上限（README §5）
MAX_TEXT_BYTES = 5 * 1024 * 1024
#: 图片预览上限，超过这个尺寸在线看也没意义
MAX_IMAGE_BYTES = 32 * 1024 * 1024
#: 一次读取的块大小
CHUNK = 256 * 1024

_TEXT_EXTENSIONS = {
    ".txt", ".md", ".markdown", ".log", ".json", ".xml", ".yaml", ".yml", ".ini",
    ".conf", ".cfg", ".csv", ".tsv", ".py", ".js", ".mjs", ".ts", ".jsx", ".tsx",
    ".c", ".h", ".cpp", ".hpp", ".cc", ".java", ".go", ".rs", ".rb", ".php", ".pl",
    ".sh", ".bash", ".zsh", ".sql", ".html", ".htm", ".css", ".scss", ".less",
    ".toml", ".properties", ".gradle", ".gitignore", ".dockerfile", ".env", ".diff",
    ".patch", ".srt", ".ass", ".vtt", ".lrc", ".nfo", ".rst", ".tex",
}

_IMAGE_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".avif": "image/avif",
}


def classify(name: str) -> str:
    """按扩展名判断预览方式：``text`` / ``image`` / ``unsupported``。"""
    ext = os.path.splitext(name)[1].lower()
    if ext in _IMAGE_TYPES:
        return "image"
    if ext in _TEXT_EXTENSIONS or not ext:
        return "text"
    return "unsupported"


def _read_limited(stream, limit: int) -> Tuple[bytes, bool]:
    """读取至多 ``limit`` 字节，返回 ``(数据, 是否被截断)``。"""
    chunks = []
    total = 0
    while total < limit:
        chunk = stream.read(min(CHUNK, limit - total))
        if not chunk:
            return b"".join(chunks), False
        chunks.append(chunk)
        total += len(chunk)
    # 再读一个字节判断是否还有后续内容
    return b"".join(chunks), bool(stream.read(1))


def serve(
    handler,
    app,
    user: GatewayUser,
    path: str,
    entry_name: str,
    encoding: Optional[str] = None,
    password_token: Optional[str] = None,
    chain: Optional[Sequence[str]] = None,
) -> None:
    """处理一次预览请求，直接写响应。``chain`` 非空时预览的是嵌套包里的文件。"""
    chain = list(chain or [])
    security.check_nest_depth(len(chain))
    if not entry_name:
        raise BadRequest("缺少必要参数：entry")

    engine, _ = archive.open_engine(
        app, user, path, encoding=encoding, password_token=password_token, chain=chain
    )
    try:
        entry = engine.find_entry(entry_name)
        if entry.kind != KIND_FILE:
            raise BadRequest("只能预览普通文件")

        info = engine.info()
        headers = {"X-Solid-Warning": "1"} if info.solid else {}

        mode = classify(entry.name)
        if mode == "unsupported":
            raise UnsupportedFormat(
                "暂不支持在线预览该类型的文件，请先解压后再查看",
                detail={"entry": entry.name},
            )

        limit = MAX_IMAGE_BYTES if mode == "image" else MAX_TEXT_BYTES
        if entry.size and entry.size > limit and mode == "image":
            raise PayloadTooLarge(
                "图片太大（%s），请解压后查看" % security.human_size(entry.size)
            )

        with engine.open_entry(entry) as stream:
            data, truncated = _read_limited(stream, limit)

        if mode == "image":
            ext = os.path.splitext(entry.name)[1].lower()
            httputil.write_bytes(
                handler, data, _IMAGE_TYPES.get(ext, "application/octet-stream"),
                extra_headers=headers,
            )
            return

        if encoding_module.looks_binary(data):
            raise UnsupportedFormat("该文件看起来是二进制内容，无法作为文本预览")

        text, detected = encoding_module.detect_text(data)
        if truncated:
            headers["X-Truncated"] = "1"
            # 截断可能切在多字节字符中间，最后一行不完整，直接丢掉更干净
            text = text.rsplit("\n", 1)[0] + "\n…（文件较大，仅显示开头 %s）" % (
                security.human_size(len(data))
            )
        headers["X-Text-Encoding"] = detected
        httputil.write_bytes(
            handler, text.encode("utf-8"), "text/plain; charset=utf-8", extra_headers=headers
        )
    finally:
        engine.close()
