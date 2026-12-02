"""cookie 文件与鉴权状态机。

唯一真相源 = 插件数据目录下的 cookie.txt（配置里不保留明文，kv 只存 csrf 与
auth_state）。状态机：

- ``MISSING``：没有 cookie 文件
- ``UNKNOWN``：有 cookie 但从未 verify（与 EXPIRED 同等拦写，宁停不错）
- ``OK``：verify 通过
- ``EXPIRED``：verify 收到 401/重定向，需要重新登录
"""
import os
import threading
from pathlib import Path

from .errors import AUTH_EXPIRED, PortalError

__all__ = [
    "OK", "EXPIRED", "MISSING", "UNKNOWN",
    "Auth", "read_cookie", "write_cookie",
]

OK = "OK"
EXPIRED = "EXPIRED"
MISSING = "MISSING"
UNKNOWN = "UNKNOWN"

_cache: dict[str, tuple[float, str]] = {}
_cache_lock = threading.Lock()


def read_cookie(path) -> str:
    """读取 cookie 文件；mtime 未变则用进程内缓存。"""
    path = Path(path)
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return ""
    key = str(path)
    with _cache_lock:
        cached = _cache.get(key)
        if cached and cached[0] == mtime:
            return cached[1]
    try:
        value = path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    with _cache_lock:
        _cache[key] = (mtime, value)
    return value


def write_cookie(path, value: str) -> None:
    """写入 cookie 文件并尽力设为 600（Windows 上为只读位，忽略失败）。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = str(value or "").strip()
    path.write_text(text, encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    with _cache_lock:
        try:
            _cache[str(path)] = (path.stat().st_mtime, text)
        except OSError:
            _cache.pop(str(path), None)


class Auth:
    """cookie 生命周期：状态查询与 verify。"""

    def __init__(self, store, cookie_path, notifier=None, client=None):
        """绑定状态库、cookie 文件、通知回调与 HTTP 客户端。"""
        self.store = store
        self.cookie_path = Path(cookie_path)
        self.notifier = notifier
        self.client = client

    def bind(self, client) -> None:
        """注入 HTTP 客户端（插件先建 Auth 再建 client）。"""
        self.client = client

    def state(self) -> str:
        """返回当前鉴权状态字符串。"""
        if not read_cookie(self.cookie_path):
            return MISSING
        return self.store.kv_get("auth_state") or UNKNOWN

    def verify(self, client=None) -> bool:
        """调 GET /api/portal/session 验证 cookie；401 置 EXPIRED 并通知。"""
        client = client or self.client
        if not read_cookie(self.cookie_path):
            return False
        if client is None:
            raise PortalError(AUTH_EXPIRED, "未注入 HTTP 客户端")
        try:
            payload = client.request("GET", "/api/portal/session")
        except PortalError as exc:
            if exc.code == AUTH_EXPIRED:
                self.store.kv_set("auth_state", EXPIRED)
                self._notify("HDSky cookie 失效", "请重新登录 HDSky 门户并更新插件 Cookie。")
                return False
            raise
        csrf = payload.get("csrfToken")
        if csrf:
            self.store.kv_set("csrf", str(csrf))
            if hasattr(client, "csrf"):
                client.csrf = str(csrf)
        self.store.kv_set("auth_state", OK)
        return True

    def _notify(self, title: str, text: str) -> None:
        """发一条通知（没有配置通知回调时静默）。"""
        if not self.notifier:
            return
        self.notifier(title=title, text=text)
