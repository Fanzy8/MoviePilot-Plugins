"""唯一 HTTP 出口：URL、cookie、CSRF、信封解析、全局限速。

硬约束（与旧容器一致）：
- 严禁 ``X-HDSky-Client`` / ``X-HDSky-Platform``。
- 全请求带浏览器 UA 与 ``Accept-Language``；POST 另带 ``Origin``、``Referer``、
  ``X-CSRF-Token``（缺一 403）。
- CSRF token 一次性：只有收到「页面安全校验已失效」时重取一次并重试一次，
  第二次仍失败即抛 ``CSRF_REJECTED``。
- 无法解析的响应一律 ``INVALID_RESPONSE``，绝不猜测重试。
- ``trust_env=False`` + 显式 ``proxies=None``：不吃 MP/系统全局代理。
"""
import threading
import time
from pathlib import Path

import requests

from .auth import read_cookie
from .errors import (
    AUTH_EXPIRED,
    AUTH_MISSING,
    CSRF_REJECTED,
    INVALID_RESPONSE,
    QUOTA_EXCEEDED,
    RATE_LIMITED,
    SERVER_ERROR,
    PortalError,
)

__all__ = [
    "PortalClient",
    "PortalError",
    "AUTH_EXPIRED",
    "AUTH_MISSING",
    "CSRF_REJECTED",
    "RATE_LIMITED",
    "SERVER_ERROR",
    "INVALID_RESPONSE",
    "QUOTA_EXCEEDED",
    "BASE_URL",
    "ORIGIN",
    "REFERER",
    "USER_AGENT",
    "MIN_REQUEST_INTERVAL",
]

BASE_URL = "https://hdsky.supertimi.de:8443"
ORIGIN = BASE_URL
REFERER = f"{BASE_URL}/portal"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)
MIN_REQUEST_INTERVAL = 5.0  # 全局 QPS ≤ 0.2
TIMEOUT = (5, 20)
STALE_CSRF_TEXT = "页面安全校验已失效"


class PortalClient:
    """同步 HTTP 客户端；全插件共享一个实例，因此限速也是全局的。"""

    def __init__(self, cookie_path, csrf: str = "", base_url: str = BASE_URL,
                 on_csrf_refresh=None, min_interval: float = MIN_REQUEST_INTERVAL,
                 clock=None, sleeper=None):
        """记录 cookie 路径、CSRF、限速参数与可注入的时钟。"""
        self.cookie_path = Path(cookie_path)
        self.csrf = csrf or ""
        self.base_url = base_url.rstrip("/")
        self.on_csrf_refresh = on_csrf_refresh
        self.min_interval = float(min_interval)
        self.timeout = TIMEOUT
        self._clock = clock or time.monotonic
        self._sleeper = sleeper or time.sleep
        self._last = 0.0
        self._lock = threading.RLock()
        self._local = threading.local()

    def _session(self) -> requests.Session:
        """线程内复用一个 Session（连接复用，但不共享 cookie jar 之外的状态）。"""
        session = getattr(self._local, "session", None)
        if session is None:
            session = requests.Session()
            session.trust_env = False
            self._local.session = session
        return session

    def _throttle_locked(self) -> None:
        """在持锁状态下保证两次请求之间至少间隔 min_interval 秒。"""
        now = self._clock()
        if self._last:
            delta = now - self._last
            if delta < self.min_interval:
                self._sleeper(self.min_interval - delta)
                now = self._clock()
        self._last = now

    def request(self, method: str, path: str, json: dict | None = None,
                _retried: bool = False) -> dict:
        """发一次请求并返回解析后的信封；所有错误都映射成 PortalError。"""
        with self._lock:
            self._throttle_locked()
            return self._request_once(method, path, json, _retried)

    def refresh_csrf(self) -> str:
        """重取一次性 CSRF token：调 GET /session，更新内存并回调持久化。"""
        payload = self.request("GET", "/api/portal/session")
        token = payload.get("csrfToken")
        if not token:
            raise PortalError(CSRF_REJECTED, "session 响应缺少 csrfToken")
        self.csrf = str(token)
        if self.on_csrf_refresh:
            self.on_csrf_refresh(self.csrf)
        return self.csrf

    def _headers(self, method: str) -> dict:
        """按方法生成请求头；POST 缺 CSRF 时本地拒绝，不发注定失败的请求。"""
        headers = {
            "Cookie": read_cookie(self.cookie_path),
            "Accept": "application/json",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Referer": REFERER,
            "User-Agent": USER_AGENT,
        }
        if method.upper() != "GET":
            if not self.csrf:
                raise PortalError(AUTH_MISSING, "缺少 X-CSRF-Token，拒绝发 POST")
            headers["Content-Type"] = "application/json"
            headers["X-CSRF-Token"] = self.csrf
            headers["Origin"] = ORIGIN
        return headers

    def _request_once(self, method: str, path: str, json: dict | None,
                      retried: bool) -> dict:
        """真正发请求并按状态码映射错误（CSRF 只重取一次）。"""
        headers = self._headers(method)
        url = f"{self.base_url}{path}"
        try:
            resp = self._session().request(
                method, url, json=json, headers=headers,
                timeout=self.timeout, allow_redirects=False,
                proxies={"http": None, "https": None},
            )
        except requests.RequestException as exc:
            raise PortalError(SERVER_ERROR, str(exc)) from exc

        if resp.status_code == 401:
            raise PortalError(AUTH_EXPIRED, "cookie 失效", 401)
        if resp.status_code == 429:
            raise PortalError(RATE_LIMITED, "被限速", 429)
        if 300 <= resp.status_code < 400:
            location = resp.headers.get("location", "")
            raise PortalError(AUTH_EXPIRED, f"重定向: {location}", resp.status_code)
        try:
            payload = resp.json()
        except ValueError as exc:
            raise PortalError(INVALID_RESPONSE, "非 JSON 响应", resp.status_code) from exc
        if resp.status_code == 403:
            message = ""
            if isinstance(payload, dict):
                message = str(payload.get("error") or "")
            if STALE_CSRF_TEXT in message and not retried:
                self.refresh_csrf()
                return self.request(method, path, json, _retried=True)
            raise PortalError(CSRF_REJECTED, message or "HTTP 403", 403)
        if resp.status_code >= 500:
            raise PortalError(SERVER_ERROR, f"HTTP {resp.status_code}", resp.status_code)
        if not isinstance(payload, dict) or not isinstance(payload.get("ok"), bool):
            raise PortalError(INVALID_RESPONSE, "缺少 ok 字段", resp.status_code)
        if not payload["ok"]:
            error = payload.get("error")
            result = payload.get("result")
            if error:
                message = str(error)
            elif isinstance(result, dict) and result.get("text"):
                message = str(result["text"])
            else:
                message = "未知错误"
            if "登录" in message:
                raise PortalError(AUTH_EXPIRED, message, resp.status_code)
            raise PortalError(SERVER_ERROR, message, resp.status_code)
        return payload
