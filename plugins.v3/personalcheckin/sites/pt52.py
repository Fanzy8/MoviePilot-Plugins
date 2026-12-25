"""52PT（52pt.site）签到。

页头红色「超级签到处」链接（``a[href=bakatestfinal.php]``，只在当天未签到时出现）→
点进去是 Cloudflare Turnstile 页面：``form#sign-form`` 带隐藏字段 ``sign_token`` /
``sign_submit`` 和 ``cf-turnstile-response``，``onTurnstileSuccess(token)`` 一拿到 token
就自动 ``form.submit()``。**直接 GET ``bakatestfinal.php`` 会进站点「安全拦截」页**，
必须从种子页点链接进入（JS ``a.click()`` 同标签跳转即可，Referer 是 torrents.php）。

签到成功页文案「连续签到 N 天，获得 M 魔力值」；已签到的日子页头不再有该链接。
"""
from __future__ import annotations

import re
import time
from typing import Any, Optional

from .base import ALREADY, BLOCKED, ERROR, NOAUTH, SUCCESS, SiteAdapter, SiteResult
from .cdp import CdpError, click_turnstile, open_page, turnstile_token

BASE = "https://52pt.site"
ENTRY_URL = BASE + "/torrents.php"      # 页头「超级签到处」链接所在的页面
PAGE_WAIT = 30                          # 等种子页加载
RESULT_WAIT = 90                        # 点链接后等 Turnstile 自动提交 + 结果页
CLICK_LINK_JS = """(() => {
  const a = Array.from(document.querySelectorAll('a')).find(
    x => (x.getAttribute('href') || '').includes('bakatestfinal.php'));
  if (!a) return '';
  a.click();
  return (a.innerText || '').trim();
})()"""


def _text(browser: Any) -> str:
    try:
        return str(browser.eval("document.body ? document.body.innerText : ''") or "")
    except Exception:
        return ""


def _balance(text: str) -> str:
    """页头魔力值，如 529,740.0。"""
    m = re.search(r"魔力值\s*\[[^\]]*\][:：]?\s*([\d,]+(?:\.\d+)?)", text or "")
    return m.group(1) if m else ""


def _judge(text: str) -> Optional[SiteResult]:
    """按页面文案判定；None 表示还没结论（页面还在验证/加载）。"""
    if "安全拦截" in text or "安全验证拦截" in text:
        return SiteResult(BLOCKED, "进了站点安全拦截页（须从种子页点链接进入），稍后自动重试")
    if "今天已经签过到了" in text or "今日已签到" in text or "已经签过到" in text:
        return SiteResult(ALREADY, "今日已签到", balance=_balance(text))
    m = re.search(r"连续签到\s*(\d+)\s*天[，,]?\s*获得\s*([\d,]+)\s*魔力值", text or "")
    if m:
        gift = ""
        g = re.search(r"🎁[^\n]*", text or "")
        if g:
            gift = g.group(0).strip()[:40]
        return SiteResult(SUCCESS, f"连续签到 {m.group(1)} 天",
                          reward=f"+{m.group(2)} 魔力值",
                          balance=_balance(text), extra=gift)
    return None


class Pt52Site(SiteAdapter):
    id = "pt52"
    name = "52PT"
    domain = "52pt.site"
    order = 66
    help_text = ("Cookie 取 MP 站点表 / CookieCloud（c_secure_uid + c_secure_pass），"
                 "从种子页点页头「超级签到处」进入签到页，Cloudflare Turnstile 由共享浏览器现场完成并自动提交。")
    retry_note = "页内重试"

    def cookie_ok(self, cookie: str) -> bool:
        return "c_secure_uid=" in (cookie or "") and "c_secure_pass=" in (cookie or "")

    def run(self, ctx: Any) -> SiteResult:
        timeout = float(getattr(ctx, "timeout", 0) or 60)
        try:
            browser, _ = open_page(ENTRY_URL, timeout=max(timeout, 60), activate=True,
                                   cookie=ctx.cookie, cookie_domain=".52pt.site")
        except CdpError as exc:
            return SiteResult(ERROR, f"打开 52PT 种子页失败：{exc}")
        try:
            # 1. 等种子页渲染出登录态
            deadline = time.monotonic() + PAGE_WAIT
            text = ""
            while time.monotonic() < deadline:
                time.sleep(1)
                text = _text(browser)
                if "欢迎回来" in text or "用户登录" in text or "登录" in text:
                    break
            if "欢迎回来" not in text:
                if "用户登录" in text or "登录" in text:
                    return SiteResult(NOAUTH, "MP 里的 52PT Cookie 已失效，请重新登录后同步")
                return SiteResult(ERROR, "52PT 种子页没加载出内容（网络或代理问题）")

            # 2. 页头找「超级签到处」链接；没有 = 今天已签到
            raw = browser.eval(CLICK_LINK_JS)
            if not raw:
                return SiteResult(ALREADY, "今日已签到（页头没有「超级签到处」入口）",
                                  balance=_balance(text))

            # 3. 签到页：Turnstile 拿到 token 页面自动提交；挂件卡住时点左 30px 一次
            deadline = time.monotonic() + RESULT_WAIT
            clicked = False
            while time.monotonic() < deadline:
                time.sleep(2)
                text = _text(browser)
                result = _judge(text)
                if result is not None:
                    return result
                if not clicked and not turnstile_token(browser):
                    clicked = click_turnstile(browser)
            return SiteResult(BLOCKED, f"Turnstile 没通过（点链接后 {RESULT_WAIT}s 页面没出签到结果）",
                              balance=_balance(text))
        except CdpError as exc:
            return SiteResult(ERROR, f"共享浏览器执行失败：{exc}")
        finally:
            browser.close()
