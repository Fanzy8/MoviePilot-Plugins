"""错误码与异常：整个插件只抛 PortalError，便于上层统一熔断。"""

AUTH_EXPIRED = "AUTH_EXPIRED"
AUTH_MISSING = "AUTH_MISSING"
CSRF_REJECTED = "CSRF_REJECTED"
RATE_LIMITED = "RATE_LIMITED"
SERVER_ERROR = "SERVER_ERROR"
INVALID_RESPONSE = "INVALID_RESPONSE"
QUOTA_EXCEEDED = "QUOTA_EXCEEDED"

__all__ = [
    "AUTH_EXPIRED",
    "AUTH_MISSING",
    "CSRF_REJECTED",
    "RATE_LIMITED",
    "SERVER_ERROR",
    "INVALID_RESPONSE",
    "QUOTA_EXCEEDED",
    "PortalError",
]


class PortalError(Exception):
    """门户请求失败的统一异常，带错误码与原始 HTTP 状态。"""

    def __init__(self, code: str, message: str, status: int | None = None):
        """记录错误码、可读信息与 HTTP 状态码。"""
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.status = status

    def __str__(self) -> str:
        """始终按当前 message 拼装，重试计数等后置修改才会体现在日志里。"""
        return f"{self.code}: {self.message}"
