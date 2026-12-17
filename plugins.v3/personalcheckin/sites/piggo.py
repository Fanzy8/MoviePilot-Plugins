"""猪猪（piggo.me）每日签到。

签到页 `/calendar`：未签到时顶部是「签到 · +N」按钮，点击后弹 Cloudflare Turnstile
（「正在验证…」），通过后页面变成「已签到 · +N」、累计/连续天数 +1、饲料 +N。
登录 Cookie 取 MP 站点表 / CookieCloud（sl-session 等），每次运行注入共享 Chromium；
Cookie 失效时页面会跳 /login。
"""
from __future__ import annotations

import json
import re
import time
from typing import Any, Dict, Optional, Tuple

from .base import ALREADY, BLOCKED, ERROR, NOAUTH, SUCCESS, SiteAdapter, SiteResult
from .cdp import CdpError, open_page

SIGN_URL = "https://piggo.me/calendar"
PAGE_WAIT = 30      # 等日历页渲染出签到区
RESULT_WAIT = 60    # 点签到后等 Turnstile 通过、页面变成「已签到」


def _text(browser: Any) -> str:
    try:
        return str(browser.eval("document.body ? document.body.innerText : ''") or "")
    except CdpError:
        return ""


def _balance(text: str) -> str:
    """顶部饲料余额，如 618,139.161 饲料。"""
    match = re.search(r"饲料[^\n]*?[:：]\s*([\d,]+(?:\.\d+)?)", text or "")
    return f"{match.group(1)} 饲料" if match else ""


def _streak(text: str) -> Tuple[str, str]:
    """「累计签到 N 天，连续 N 天」。"""
    match = re.search(r"累计签到\s*(\d+)\s*天[，,]\s*连续\s*(\d+)\s*天", text or "")
    return (match.group(1), match.group(2)) if match else ("", "")


def _signed(text: str) -> bool:
    return "已签到" in (text or "")


def _logged_out(text: str) -> bool:
    return "用账号登录" in (text or "") or "输入用户名与密码" in (text or "")


def _find_sign_button(browser: Any) -> Optional[Dict[str, Any]]:
    """找「签到 · +N」按钮的屏幕坐标（排除补签/已签到）。"""
    raw = browser.eval("""(() => {
      const b = Array.from(document.querySelectorAll('button')).find(
        x => x.innerText.includes('签到') && !x.innerText.includes('补') && !x.innerText.includes('已签到'));
      if (!b) return '';
      const r = b.getBoundingClientRect();
      if (!r.width || !r.height) return '';
      return JSON.stringify({x: r.x + r.width / 2, y: r.y + r.height / 2, text: b.innerText.trim()});
    })()""")
    if not raw:
        return None
    try:
        return json.loads(str(raw))
    except (TypeError, ValueError):
        return None


class PiggoSite(SiteAdapter):
    """猪猪签到（共享浏览器 + 注入 MP Cookie）。"""

    id = "piggo"
    name = "猪猪"
    domain = "piggo.me"
    order = 65
    help_text = ("Cookie 取 MP 站点表 / CookieCloud（sl-session 等），每次运行注入共享浏览器；"
                 "打开日历页点「签到」，Cloudflare Turnstile 由浏览器自动通过。")

    def cookie_ok(self, cookie: str) -> bool:
        # 登录态靠 sl-session；jwt 是旧字段（7 月的已过期值仍留在浏览器里）
        return "sl-session=" in (cookie or "")

    def _result(self, status: str, message: str, text: str) -> SiteResult:
        total, streak = _streak(text)
        extra = f"累计 {total} 天 / 连续 {streak} 天" if total else ""
        return SiteResult(status, message, balance=_balance(text), extra=extra)

    def run(self, ctx: Any) -> SiteResult:
        timeout = float(getattr(ctx, "timeout", 0) or 60)
        try:
            browser, _ = open_page(SIGN_URL, timeout=timeout, activate=True,
                                   cookie=ctx.cookie, cookie_domain=".piggo.me")
        except CdpError as exc:
            return SiteResult(ERROR, f"打开签到页失败：{exc}")
        try:
            # 等页面渲染出「已签到」或「签到」按钮（两者出现有先后，轮询到其一为止）
            deadline = time.monotonic() + PAGE_WAIT
            text = ""
            button: Optional[Dict[str, Any]] = None
            while time.monotonic() < deadline:
                time.sleep(2)
                text = _text(browser)
                try:
                    href = str(browser.eval("location.href") or "")
                except CdpError:
                    href = ""
                if _logged_out(text) or "/login" in href:
                    return SiteResult(NOAUTH, "MP 里的猪猪 Cookie 已失效，请重新登录后同步")
                if _signed(text):
                    return self._result(ALREADY, "今日已签到", text)
                button = _find_sign_button(browser)
                if button:
                    break
            if not button:
                if not text:
                    return SiteResult(ERROR, "签到页没加载出内容")
                return SiteResult(ERROR, "没找到「签到」按钮（页面结构可能变了）")
            reward = re.search(r"\+(\d+)", str(button.get("text") or ""))
            browser.mouse("mouseMoved", button["x"], button["y"])
            browser.mouse("mousePressed", button["x"], button["y"], buttons=1, click_count=1)
            browser.mouse("mouseReleased", button["x"], button["y"], buttons=0, click_count=1)

            deadline = time.monotonic() + RESULT_WAIT
            while time.monotonic() < deadline:
                time.sleep(2)
                text = _text(browser)
                if _signed(text):
                    result = self._result(SUCCESS, "签到成功", text)
                    if reward:
                        result.reward = f"+{reward.group(1)} 饲料"
                    return result
            return SiteResult(BLOCKED, f"Turnstile 没过（点签到后 {RESULT_WAIT}s 页面没变成已签到）")
        except CdpError as exc:
            return SiteResult(ERROR, f"共享浏览器执行失败：{exc}")
        finally:
            browser.close()
