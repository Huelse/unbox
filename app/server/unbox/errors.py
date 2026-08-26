"""统一异常与错误码定义。

所有面向用户的 ``message`` 使用中文；``code`` 为稳定的机器可读标识，前端据此做分支。
HTTP 层由 :func:`unbox.httputil.write_error` 统一渲染为
``{"error": {"code": ..., "message": ...}}``。
"""

from __future__ import annotations

from typing import Any, Optional


class AppError(Exception):
    """带错误码与 HTTP 状态的业务异常基类。"""

    code: str = "internal_error"
    status: int = 500
    message: str = "服务内部错误"

    def __init__(
        self,
        message: Optional[str] = None,
        *,
        code: Optional[str] = None,
        status: Optional[int] = None,
        detail: Any = None,
    ) -> None:
        self.message = message or type(self).message
        self.code = code or type(self).code
        self.status = status or type(self).status
        self.detail = detail
        super().__init__(self.message)

    def to_dict(self) -> dict:
        body: dict = {"code": self.code, "message": self.message}
        if self.detail is not None:
            body["detail"] = self.detail
        return {"error": body}


class BadRequest(AppError):
    code = "bad_request"
    status = 400
    message = "请求参数不合法"


class Unauthorized(AppError):
    code = "unauthorized"
    status = 401
    message = "无法确认用户身份"


class Forbidden(AppError):
    code = "forbidden"
    status = 403
    message = "没有访问该路径的权限"


class NotFound(AppError):
    code = "not_found"
    status = 404
    message = "资源不存在"


class Conflict(AppError):
    code = "conflict"
    status = 409
    message = "资源状态冲突"


class PayloadTooLarge(AppError):
    code = "payload_too_large"
    status = 413
    message = "请求体过大"


class SecurityError(AppError):
    """安全校验层拒绝的操作（路径穿越、链接逃逸、解压炸弹等）。"""

    code = "security_violation"
    status = 400
    message = "压缩包内容未通过安全校验"


class PasswordRequired(AppError):
    code = "password_required"
    status = 401
    message = "该压缩包已加密，请先输入密码"


class PasswordWrong(AppError):
    code = "password_wrong"
    status = 401
    message = "密码不正确"


class UnsupportedFormat(AppError):
    code = "unsupported_format"
    status = 415
    message = "暂不支持该压缩格式"


class EngineUnavailable(AppError):
    code = "engine_unavailable"
    status = 503
    message = "处理该格式所需的组件不可用"


class ArchiveBroken(AppError):
    code = "archive_broken"
    status = 422
    message = "压缩包已损坏或不完整"


class VolumeMissing(AppError):
    code = "volume_missing"
    status = 422
    message = "分卷压缩包缺少分卷文件"


class Canceled(AppError):
    code = "canceled"
    status = 499
    message = "操作已取消"
