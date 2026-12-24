"""共享 Chromium 的 CDP 客户端：给需要真浏览器的站点用（Turnstile / 阿里云滑块）。

共享 Chromium 容器（jlesage/chromium）暴露 CDP 9222，登录态跨重启保留。
插件在 MP 容器里直连它，后台开标签页执行，不打扰用户当前页面。
"""
from __future__ import annotations

import json
import os
import time
import urllib.request
from typing import Any, Optional, Tuple

try:
    import websocket  # type: ignore  # websocket-client，MP 镜像自带
except Exception:  # pragma: no cover
    websocket = None

DEFAULT_CDP = os.environ.get("PERSONALCHECKIN_CDP_URL", "http://192.168.31.211:9222")


class CdpError(RuntimeError):
    pass


class CdpBrowser:
    """一次会话：连上浏览器，按需开标签页、执行 JS、发鼠标事件。"""

    def __init__(self, endpoint: str = "", timeout: float = 60) -> None:
        if websocket is None:
            raise CdpError("缺少 websocket-client，无法连接共享浏览器")
        self.endpoint = (endpoint or DEFAULT_CDP).rstrip("/")
        self.timeout = timeout
        self.ws = None
        self._mid = 0
        self.session_id = ""
        self.target_id = ""

    # ---------------------------------------------------------------- 连接
    def connect(self) -> "CdpBrowser":
        try:
            ver = json.load(urllib.request.urlopen(self.endpoint + "/json/version", timeout=10))
        except Exception as exc:
            raise CdpError(f"连不上共享浏览器 {self.endpoint}：{type(exc).__name__}: {exc}")
        ws_url = ver.get("webSocketDebuggerUrl")
        if not ws_url:
            raise CdpError("共享浏览器没返回 webSocketDebuggerUrl")
        self.ws = websocket.create_connection(ws_url, timeout=self.timeout, max_size=None)
        return self

    def send(self, method: str, params: Optional[dict] = None, session_id: Optional[str] = None) -> dict:
        if self.ws is None:
            raise CdpError("CDP 未连接")
        self._mid += 1
        msg: dict = {"id": self._mid, "method": method, "params": params or {}}
        sid = self.session_id if session_id is None else session_id
        if sid:
            msg["sessionId"] = sid
        self.ws.send(json.dumps(msg))
        while True:
            raw = self.ws.recv()
            if not raw:
                raise CdpError("CDP 连接被关闭")
            data = json.loads(raw)
            if data.get("id") == self._mid:
                if "error" in data:
                    raise CdpError(f"{method} 失败：{data['error']}")
                return data.get("result", {})

    def open_tab(self, url: str, activate: bool = False) -> str:
        res = self.send("Target.createTarget", {"url": url, "background": not activate}, "")
        self.target_id = res["targetId"]
        att = self.send("Target.attachToTarget", {"targetId": self.target_id, "flatten": True}, "")
        self.session_id = att["sessionId"]
        return self.target_id

    def close_tab(self) -> None:
        try:
            if self.target_id:
                self.send("Target.closeTarget", {"targetId": self.target_id}, "")
        except Exception:
            pass
        self.target_id = ""
        self.session_id = ""

    def close(self) -> None:
        self.close_tab()
        try:
            if self.ws:
                self.ws.close()
        except Exception:
            pass
        self.ws = None

    # ------------------------------------------------------------- 执行 JS
    def eval(self, expression: str, await_promise: bool = True) -> Any:
        res = self.send("Runtime.evaluate", {
            "expression": expression,
            "awaitPromise": await_promise,
            "returnByValue": True,
            "userGesture": True,
        })
        if res.get("exceptionDetails"):
            detail = res["exceptionDetails"]
            raise CdpError("页面脚本出错：" + str(detail.get("text") or detail)[:200])
        return res.get("result", {}).get("value")

    def eval_json(self, expression: str) -> Any:
        value = self.eval(expression)
        if value is None:
            return None
        try:
            return json.loads(value)
        except (TypeError, ValueError):
            return value

    def wait_for(self, expression: str, timeout: float = 30, interval: float = 1.0) -> bool:
        """轮询一段返回布尔值的 JS，直到为真或超时。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if self.eval(expression):
                    return True
            except Exception:
                pass
            time.sleep(interval)
        return False

    # ------------------------------------------------------------- Cookie
    def set_cookies(self, cookie: str, domain: str) -> int:
        """把 cookie 字符串写进共享浏览器的 cookie 库（当前标签页会话）。

        domain 传 ``.ourbits.club`` 这种带点形式，子域也能带上。值来自 MP 站点表
        / CookieCloud，每次运行都重新注入，不依赖浏览器里遗留的登录态。
        """
        count = 0
        for chunk in (cookie or "").split(";"):
            if "=" not in chunk:
                continue
            name, value = chunk.split("=", 1)
            name = name.strip()
            value = value.strip()
            if not name or not value:
                continue
            try:
                self.send("Network.setCookie", {
                    "name": name, "value": value, "domain": domain,
                    "path": "/", "secure": True,
                })
                count += 1
            except CdpError:
                continue
        return count

    def navigate(self, url: str) -> None:
        """当前标签页跳到 url（cookie 注入后再导航用）。"""
        self.send("Page.navigate", {"url": url})

    # ------------------------------------------------------------- 鼠标
    def mouse(self, kind: str, x: float, y: float, buttons: int = 0, click_count: int = 0) -> None:
        params: dict = {"type": kind, "x": round(float(x), 1), "y": round(float(y), 1)}
        if kind != "mouseMoved" or buttons:
            params["button"] = "left"
        if buttons:
            params["buttons"] = buttons
        if click_count:
            params["clickCount"] = click_count
        self.send("Input.dispatchMouseEvent", params)


def turnstile_token(browser: Any) -> str:
    """页面上 Turnstile 隐藏输入框里的 token（还没通过时是空串）。"""
    try:
        return str(browser.eval(
            "(document.querySelector('[name=cf-turnstile-response]')||{}).value||''"
        ) or "")
    except Exception:
        return ""


def click_turnstile(browser: Any, selectors: Tuple[str, ...] = (".cf-turnstile", ".ts-box")) -> bool:
    """点一下 Turnstile 挂件（左边缘内 30px、垂直居中）。

    实测（2026-12-23）：挂件渲染出来、停在「正在验证…」不出 token 时，往挂件左侧
    30px 处发一次真实鼠标点击，几秒内就出 token（OurBits、猪猪各一次）。此前只
    移动鼠标不点击，连续多天等满 120 秒也不出 token。找不到挂件或尺寸为 0 时
    返回 False（下一轮轮询再试）。

    挂件容器按站点不同：OurBits 是标准 ``.cf-turnstile``，猪猪是自绘的 ``.ts-box``
    （页面里没有 ``.cf-turnstile``，之前因此从没点到过猪猪挂件）。按 selectors
    顺序找第一个有尺寸的。
    """
    js = (
        "(() => {const sels=" + json.dumps(list(selectors)) + ";"
        "for (const s of sels) {const e=document.querySelector(s);"
        "if(!e)continue;const r=e.getBoundingClientRect();"
        "if(!r.width||!r.height)continue;"
        "return JSON.stringify({x:r.x,y:r.y,w:r.width,h:r.height});}"
        "return '';})()"
    )
    try:
        raw = str(browser.eval(js) or "")
    except Exception:
        return False
    if not raw.startswith("{"):
        return False
    try:
        rect = json.loads(raw)
    except (TypeError, ValueError):
        return False
    cx = float(rect["x"]) + 30
    cy = float(rect["y"]) + float(rect["h"]) / 2
    try:
        browser.mouse("mouseMoved", cx, cy)
        browser.mouse("mousePressed", cx, cy, buttons=1, click_count=1)
        browser.mouse("mouseReleased", cx, cy, buttons=0, click_count=1)
        return True
    except CdpError:
        return False


def open_page(url: str, endpoint: str = "", timeout: float = 60, activate: bool = False,
              cookie: str = "", cookie_domain: str = "") -> Tuple[CdpBrowser, str]:
    """连上共享浏览器并开一个标签页，返回 (browser, target_id)。

    传了 ``cookie`` + ``cookie_domain`` 时先在 about:blank 上把 Cookie 注入
    浏览器的 cookie 库，再导航到目标地址（登录态来自 MP 站点表 / CookieCloud）。
    """
    browser = CdpBrowser(endpoint, timeout=timeout).connect()
    try:
        if cookie and cookie_domain:
            browser.open_tab("about:blank", activate=activate)
            browser.set_cookies(cookie, cookie_domain)
            browser.navigate(url)
        else:
            browser.open_tab(url, activate=activate)
    except Exception:
        browser.close()
        raise
    return browser, browser.target_id


def page_text_expr(limit: int = 4000) -> str:
    return f"(document.body ? document.body.innerText : '').replace(/\\s+/g, ' ').slice(0, {int(limit)})"
